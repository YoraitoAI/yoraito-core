"""Snapshot storage: Parquet files on disk, queried with DuckDB.

Layout under the storage root::

    tenants/<tenant_id>/<dataset>/<snapshot_id>.parquet
    tenants/<tenant_id>/snapshots.jsonl        # one line per snapshot

Each sync writes a new snapshot instead of overwriting, so any earlier
version can be read back, compared, or cited as evidence. A sync whose content
is identical to the latest snapshot does not create a new one.

The PRD sketched ``tenants/{tenant_id}/{year}.parquet``. Snapshot files keep
that idea (Parquet per tenant) and add history. A general ledger can be
partitioned by year inside a snapshot when it gets large.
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

from .ledger import DATASETS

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

    def to_dict(self) -> dict:
        return asdict(self)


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

    def _file(self, tenant_id: str, dataset: str, snapshot_id: str) -> Path:
        return self._tenant_dir(tenant_id) / _check_id("dataset", dataset) / f"{_check_id('snapshot_id', snapshot_id)}.parquet"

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

    def latest(self, tenant_id: str, dataset: str) -> SnapshotInfo | None:
        snaps = self.snapshots(tenant_id, dataset)
        return snaps[-1] if snaps else None

    def get(self, tenant_id: str, dataset: str, snapshot_id: str) -> SnapshotInfo:
        for info in self.snapshots(tenant_id, dataset):
            if info.snapshot_id == snapshot_id:
                return info
        raise KeyError(snapshot_id)

    def write(self, tenant_id: str, dataset: str, table: pa.Table, params: dict | None = None,
              now: datetime | None = None) -> tuple[SnapshotInfo, bool]:
        """Store ``table`` as a new snapshot. Returns ``(info, created)``."""
        schema = DATASETS[dataset]
        if not table.schema.equals(schema):
            table = table.cast(schema)
        digest = content_hash(table)
        with self._lock:
            latest = self.latest(tenant_id, dataset)
            if latest is not None and latest.content_hash == digest and latest.params == (params or {}):
                return latest, False
            now = now or datetime.now(timezone.utc)
            snapshot_id = f"{now.strftime('%Y%m%dT%H%M%S%fZ')}-{digest[:8]}"
            path = self._file(tenant_id, dataset, snapshot_id)
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".parquet.tmp")
            pq.write_table(table, tmp, compression="snappy")
            tmp.replace(path)
            info = SnapshotInfo(
                snapshot_id=snapshot_id,
                tenant_id=tenant_id,
                dataset=dataset,
                created_at=now.isoformat(),
                row_count=table.num_rows,
                content_hash=digest,
                params=params or {},
            )
            with (self._tenant_dir(tenant_id) / "snapshots.jsonl").open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(info.to_dict(), sort_keys=True) + "\n")
            return info, True

    def read(self, tenant_id: str, dataset: str, snapshot_id: str | None = None) -> tuple[SnapshotInfo, pa.Table]:
        info = self.get(tenant_id, dataset, snapshot_id) if snapshot_id else self.latest(tenant_id, dataset)
        if info is None:
            raise KeyError(f"no {dataset} snapshot for {tenant_id}")
        return info, pq.read_table(self._file(tenant_id, dataset, info.snapshot_id))

    def query(self, sql: str, tenant_id: str, dataset: str, snapshot_id: str | None = None,
              params: list | None = None) -> pa.Table:
        """Run SQL against one snapshot, exposed to the query as the view ``t``."""
        info, _ = self.read(tenant_id, dataset, snapshot_id)
        path = self._file(tenant_id, dataset, info.snapshot_id)
        con = duckdb.connect()
        try:
            # DDL cannot take prepared parameters, so the view comes from the relation API.
            con.read_parquet(str(path)).create_view("t")
            return _arrow(con.sql(sql, params=params or None))
        finally:
            con.close()

    def diff_trial_balance(self, tenant_id: str, from_snapshot: str, to_snapshot: str) -> list[dict]:
        """Accounts whose debit or credit changed between two snapshots."""
        a = self._file(tenant_id, "trial_balance", self.get(tenant_id, "trial_balance", from_snapshot).snapshot_id)
        b = self._file(tenant_id, "trial_balance", self.get(tenant_id, "trial_balance", to_snapshot).snapshot_id)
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
