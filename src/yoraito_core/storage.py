"""Snapshot storage: Parquet files on disk, queried with DuckDB.

Layout under the storage root::

    tenants/<tenant_id>/<dataset>/<snapshot_id>.parquet
    tenants/<tenant_id>/<dataset>/<partition>/<snapshot_id>.parquet
    tenants/<tenant_id>/snapshots.jsonl        # one line per snapshot

Each sync writes a new snapshot instead of overwriting, so any earlier
version can be read back, compared, or cited as evidence. A sync whose content
is identical to the latest snapshot does not create a new one.

Large datasets are partitioned: the general ledger by month, reports by the
parameters they were run with. Each partition has its own snapshot history,
so re-pulling one changed month leaves the other months alone. The current
state of a dataset is the latest snapshot of every partition.

The PRD sketched ``tenants/{tenant_id}/{year}.parquet``. This keeps Parquet
per tenant and adds history and partitions.
"""

from __future__ import annotations

import hashlib
import json
import re
import threading
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq

from .ledger import DATASETS, conform

_SAFE_ID = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")


@dataclass(frozen=True)
class SnapshotInfo:
    snapshot_id: str
    tenant_id: str
    dataset: str
    created_at: str
    row_count: int
    content_hash: str
    params: dict
    partition: str | None = None

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class QueryResult:
    columns: list[str]
    rows: list[tuple]
    truncated: bool


# Applied after the datasets are loaded; lock_configuration last so a query cannot undo the rest.
_READONLY_SETTINGS = (
    "enable_external_access=false",
    "autoinstall_known_extensions=false",
    "autoload_known_extensions=false",
    "allow_community_extensions=false",
    "lock_configuration=true",
)


def _check_id(kind: str, value: str) -> str:
    if not _SAFE_ID.match(value) or value in (".", ".."):
        raise ValueError(f"invalid {kind}: {value!r}")
    return value


def content_hash(table: pa.Table) -> str:
    """Hash of the rows, independent of row order and Parquet writer version."""
    rows = sorted(json.dumps(r, sort_keys=True, default=str) for r in table.to_pylist())
    digest = hashlib.sha256()
    digest.update(json.dumps(table.schema.names).encode())
    for row in rows:
        digest.update(row.encode())
        digest.update(b"\n")
    return digest.hexdigest()


def _arrow(cursor) -> pa.Table:
    # DuckDB 2.0 renamed fetch_arrow_table to to_arrow_table.
    fetch = getattr(cursor, "to_arrow_table", None) or cursor.fetch_arrow_table
    return fetch()


class SnapshotStore:
    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        self._lock = threading.Lock()

    def _tenant_dir(self, tenant_id: str) -> Path:
        return self.root / "tenants" / _check_id("tenant_id", tenant_id)

    def _dataset_dir(self, tenant_id: str, dataset: str, partition: str | None) -> Path:
        path = self._tenant_dir(tenant_id) / _check_id("dataset", dataset)
        return path / _check_id("partition", partition) if partition is not None else path

    def _path(self, info: SnapshotInfo) -> Path:
        return (self._dataset_dir(info.tenant_id, info.dataset, info.partition)
                / f"{_check_id('snapshot_id', info.snapshot_id)}.parquet")

    def tenants(self) -> list[str]:
        base = self.root / "tenants"
        if not base.exists():
            return []
        return sorted(p.name for p in base.iterdir() if (p / "snapshots.jsonl").exists())

    def snapshots(self, tenant_id: str, dataset: str | None = None) -> list[SnapshotInfo]:
        manifest = self._tenant_dir(tenant_id) / "snapshots.jsonl"
        if not manifest.exists():
            return []
        out = []
        for line in manifest.read_text(encoding="utf-8").splitlines():
            if line.strip():
                info = SnapshotInfo(**json.loads(line))
                if dataset is None or info.dataset == dataset:
                    out.append(info)
        return out

    def latest(self, tenant_id: str, dataset: str, partition: str | None = None) -> SnapshotInfo | None:
        snaps = [s for s in self.snapshots(tenant_id, dataset) if s.partition == partition]
        return snaps[-1] if snaps else None

    def current(self, tenant_id: str, dataset: str) -> list[SnapshotInfo]:
        """The latest snapshot of each partition (one item for an unpartitioned dataset)."""
        latest: dict[str | None, SnapshotInfo] = {}
        for info in self.snapshots(tenant_id, dataset):
            latest[info.partition] = info
        return [latest[k] for k in sorted(latest, key=lambda k: (k is not None, k or ""))]

    def get(self, tenant_id: str, dataset: str, snapshot_id: str) -> SnapshotInfo:
        for info in self.snapshots(tenant_id, dataset):
            if info.snapshot_id == snapshot_id:
                return info
        raise KeyError(snapshot_id)

    def write(self, tenant_id: str, dataset: str, table: pa.Table, params: dict | None = None,
              now: datetime | None = None, partition: str | None = None) -> tuple[SnapshotInfo, bool]:
        """Store ``table`` as a new snapshot of ``partition``. Returns ``(info, created)``."""
        schema = DATASETS[dataset]
        if not table.schema.equals(schema):
            table = table.cast(schema)
        if partition is not None:
            _check_id("partition", partition)
        digest = content_hash(table)
        with self._lock:
            latest = self.latest(tenant_id, dataset, partition)
            if latest is not None and latest.content_hash == digest and latest.params == (params or {}):
                return latest, False
            now = now or datetime.now(timezone.utc)
            info = SnapshotInfo(
                snapshot_id=f"{now.strftime('%Y%m%dT%H%M%S%fZ')}-{digest[:8]}",
                tenant_id=tenant_id,
                dataset=dataset,
                created_at=now.isoformat(),
                row_count=table.num_rows,
                content_hash=digest,
                params=params or {},
                partition=partition,
            )
            path = self._path(info)
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".parquet.tmp")
            pq.write_table(table, tmp, compression="snappy")
            tmp.replace(path)
            with (self._tenant_dir(tenant_id) / "snapshots.jsonl").open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(info.to_dict(), sort_keys=True) + "\n")
            return info, True

    def read(self, tenant_id: str, dataset: str, snapshot_id: str | None = None,
             partition: str | None = None) -> tuple[SnapshotInfo, pa.Table]:
        info = self.get(tenant_id, dataset, snapshot_id) if snapshot_id else self.latest(tenant_id, dataset, partition)
        if info is None:
            raise KeyError(f"no {dataset} snapshot for {tenant_id}")
        return info, conform(pq.read_table(self._path(info)), DATASETS[dataset])

    def read_current(self, tenant_id: str, dataset: str) -> tuple[list[SnapshotInfo], pa.Table]:
        """All partitions of a dataset at their latest snapshot, as one table."""
        infos = self.current(tenant_id, dataset)
        if not infos:
            return [], DATASETS[dataset].empty_table()
        schema = DATASETS[dataset]
        return infos, pa.concat_tables([conform(pq.read_table(self._path(i)), schema) for i in infos])

    def query(self, sql: str, tenant_id: str, dataset: str, snapshot_id: str | None = None,
              params: list | None = None) -> pa.Table:
        """Run SQL against one snapshot (or, without ``snapshot_id``, the
        dataset's current state), exposed to the query as the view ``t``."""
        if snapshot_id:
            paths = [str(self._path(self.get(tenant_id, dataset, snapshot_id)))]
        else:
            paths = [str(self._path(i)) for i in self.current(tenant_id, dataset)]
            if not paths:
                raise KeyError(f"no {dataset} snapshot for {tenant_id}")
        con = duckdb.connect()
        try:
            # DDL cannot take prepared parameters, so the view comes from the relation API.
            # union_by_name: snapshots written before a column was added still read.
            con.read_parquet(paths, union_by_name=True).create_view("t")
            return _arrow(con.sql(sql, params=params or None))
        finally:
            con.close()

    def sql(self, tenant_id: str, sql: str, params: list | None = None) -> pa.Table:
        """Run SQL across a tenant's datasets. Each dataset with data is a view
        of its current state, named after the dataset (``general_ledger``,
        ``master_data``, ...)."""
        con = duckdb.connect()
        try:
            for dataset in DATASETS:
                paths = [str(self._path(i)) for i in self.current(tenant_id, dataset)]
                if paths:
                    con.read_parquet(paths, union_by_name=True).create_view(dataset)
            return _arrow(con.sql(sql, params=params or None))
        finally:
            con.close()

    def sql_readonly(self, tenant_id: str, sql: str, params: list | None = None, limit: int = 1000,
                     timeout_seconds: float = 30.0) -> QueryResult:
        """Run SQL that arrives from outside (an AI agent, a user) over a tenant's datasets.

        * Exactly one ``SELECT`` (``WITH ... SELECT`` and ``SUMMARIZE`` count).
          ``COPY``, ``ATTACH``, ``INSTALL``, ``SET``, ``PRAGMA`` and DDL are refused
          before anything runs.
        * The datasets the query names are copied into an in-memory database
          first; then file access and extension loading are switched off and the
          settings locked, so the query cannot read or write any file, including
          other tenants' data.
        * At most ``limit`` rows come back (``truncated`` says whether there were
          more), and a query still running after ``timeout_seconds`` is stopped.
        """
        if not 1 <= limit <= 100_000:
            raise ValueError("limit must be 1-100000")
        con = duckdb.connect()
        try:
            statements = con.extract_statements(sql)
            if len(statements) != 1 or statements[0].type != duckdb.StatementType.SELECT:
                raise ValueError("only a single read-only SELECT statement is allowed")
            for dataset in DATASETS:
                if not re.search(rf"\b{dataset}\b", sql, re.IGNORECASE):
                    continue
                _, table = self.read_current(tenant_id, dataset)
                con.from_arrow(table).to_table(dataset)
            for setting in _READONLY_SETTINGS:
                con.execute(f"SET {setting}")
            timer = threading.Timer(timeout_seconds, con.interrupt)
            timer.start()
            try:
                cursor = con.execute(sql, params or [])
                columns = [d[0] for d in cursor.description]
                rows = cursor.fetchmany(limit + 1)
            except duckdb.InterruptException:
                raise TimeoutError(f"query stopped after {timeout_seconds:g} seconds") from None
            finally:
                timer.cancel()
            return QueryResult(columns=columns, rows=rows[:limit], truncated=len(rows) > limit)
        finally:
            con.close()

    def diff_trial_balance(self, tenant_id: str, from_snapshot: str, to_snapshot: str) -> list[dict]:
        """Accounts whose debit or credit changed between two snapshots."""
        a = self._path(self.get(tenant_id, "trial_balance", from_snapshot))
        b = self._path(self.get(tenant_id, "trial_balance", to_snapshot))
        con = duckdb.connect()
        try:
            rows = con.execute(
                """
                SELECT coalesce(b.account_id, a.account_id) AS account_id,
                       coalesce(b.account_name, a.account_name) AS account_name,
                       coalesce(a.debit, 0) - coalesce(a.credit, 0) AS before_net,
                       coalesce(b.debit, 0) - coalesce(b.credit, 0) AS after_net,
                       CASE WHEN a.account_id IS NULL THEN 'added'
                            WHEN b.account_id IS NULL THEN 'removed'
                            ELSE 'changed' END AS change
                FROM read_parquet(?) a
                FULL OUTER JOIN read_parquet(?) b ON a.account_id = b.account_id
                WHERE a.account_id IS NULL OR b.account_id IS NULL
                   OR a.debit <> b.debit OR a.credit <> b.credit
                ORDER BY account_id
                """,
                [str(a), str(b)],
            ).fetchall()
        finally:
            con.close()
        return [
            {"account_id": r[0], "account_name": r[1], "before_net": r[2], "after_net": r[3],
             "delta": r[3] - r[2], "change": r[4]}
            for r in rows
        ]
