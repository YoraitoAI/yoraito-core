from datetime import date, datetime, timezone
from decimal import Decimal

import pytest

from yoraito_core.ledger import to_table, trial_balance_totals
from yoraito_core.storage import SnapshotStore


def tb_rows(checking: str = "100.00", rent: str = "50.00") -> list[dict]:
    base = {"tenant_id": "demo", "source_system": "quickbooks", "as_of": date(2026, 10, 31), "currency": "USD"}
    return [
        {**base, "account_id": "35", "account_name": "Checking", "debit": Decimal(checking), "credit": Decimal(0),
         "source_ref": "qbo:test#row=1"},
        {**base, "account_id": "7", "account_name": "Rent", "debit": Decimal(rent), "credit": Decimal(0),
         "source_ref": "qbo:test#row=2"},
        {**base, "account_id": "61", "account_name": "Equity", "debit": Decimal(0),
         "credit": Decimal(checking) + Decimal(rent), "source_ref": "qbo:test#row=3"},
    ]


def test_write_read_and_dedupe(tmp_path):
    store = SnapshotStore(tmp_path)
    first, created = store.write("demo", "trial_balance", to_table("trial_balance", tb_rows()), {"as_of": "2026-10-31"})
    assert created and first.row_count == 3
    again, created_again = store.write("demo", "trial_balance", to_table("trial_balance", list(reversed(tb_rows()))),
                                       {"as_of": "2026-10-31"})
    assert not created_again and again.snapshot_id == first.snapshot_id
    info, table = store.read("demo", "trial_balance")
    assert info.snapshot_id == first.snapshot_id
    assert trial_balance_totals(table) == (Decimal("150.0000"), Decimal("150.0000"))
    assert store.tenants() == ["demo"]


def test_new_content_new_snapshot_and_diff(tmp_path):
    store = SnapshotStore(tmp_path)
    a, _ = store.write("demo", "trial_balance", to_table("trial_balance", tb_rows()), {},
                       now=datetime(2026, 11, 1, tzinfo=timezone.utc))
    b, created = store.write("demo", "trial_balance", to_table("trial_balance", tb_rows(rent="75.00")), {},
                             now=datetime(2026, 11, 2, tzinfo=timezone.utc))
    assert created and a.snapshot_id != b.snapshot_id
    assert [s.snapshot_id for s in store.snapshots("demo", "trial_balance")] == [a.snapshot_id, b.snapshot_id]
    _, old = store.read("demo", "trial_balance", a.snapshot_id)
    assert old.num_rows == 3
    diff = {d["account_id"]: d for d in store.diff_trial_balance("demo", a.snapshot_id, b.snapshot_id)}
    assert set(diff) == {"7", "61"}
    assert diff["7"]["delta"] == Decimal("25.0000")
    assert diff["61"]["delta"] == Decimal("-25.0000")


def test_query_runs_on_one_snapshot(tmp_path):
    store = SnapshotStore(tmp_path)
    store.write("demo", "trial_balance", to_table("trial_balance", tb_rows()), {})
    result = store.query("SELECT sum(debit) AS d FROM t WHERE account_id <> ?", "demo", "trial_balance", params=["7"])
    assert result.column("d").to_pylist() == [Decimal("100.0000")]


@pytest.mark.parametrize("tenant", ["../etc", "a/b", "", ".."])
def test_rejects_path_tricks(tmp_path, tenant):
    store = SnapshotStore(tmp_path)
    with pytest.raises(ValueError):
        store.write(tenant, "trial_balance", to_table("trial_balance", tb_rows()), {})


def test_required_columns_enforced():
    rows = tb_rows()
    rows[0]["account_name"] = None
    with pytest.raises(ValueError, match="account_name"):
        to_table("trial_balance", rows)


def test_partitions_replace_only_their_own_month(tmp_path):
    store = SnapshotStore(tmp_path)
    sep = tb_rows(checking="100.00")
    oct_ = tb_rows(checking="200.00")
    store.write("demo", "trial_balance", to_table("trial_balance", sep), {"m": 9}, partition="2026-09",
                now=datetime(2026, 11, 1, tzinfo=timezone.utc))
    store.write("demo", "trial_balance", to_table("trial_balance", oct_), {"m": 10}, partition="2026-10",
                now=datetime(2026, 11, 1, 1, tzinfo=timezone.utc))
    infos, table = store.read_current("demo", "trial_balance")
    assert [i.partition for i in infos] == ["2026-09", "2026-10"]
    assert table.num_rows == 6
    # October again, with different content: September is untouched.
    store.write("demo", "trial_balance", to_table("trial_balance", tb_rows(checking="300.00")), {"m": 10},
                partition="2026-10", now=datetime(2026, 11, 2, tzinfo=timezone.utc))
    infos, table = store.read_current("demo", "trial_balance")
    assert len(infos) == 2 and table.num_rows == 6
    checking = sorted(v for v, a in zip(table.column("debit").to_pylist(), table.column("account_id").to_pylist())
                      if a == "35")
    assert checking == [Decimal("100.0000"), Decimal("300.0000")]
    assert store.latest("demo", "trial_balance") is None  # no unpartitioned snapshot
    assert store.latest("demo", "trial_balance", "2026-09").params == {"m": 9}
    total = store.query("SELECT sum(debit) AS d FROM t WHERE account_id = '35'", "demo", "trial_balance")
    assert total.column("d").to_pylist() == [Decimal("400.0000")]


def test_sql_joins_datasets(tmp_path):
    store = SnapshotStore(tmp_path)
    store.write("demo", "trial_balance", to_table("trial_balance", tb_rows()), {})
    master = [{"tenant_id": "demo", "source_system": "quickbooks", "entity_type": "Account", "entity_id": "35",
               "name": "Checking", "record_json": "{}", "source_ref": "qbo:Account/35"}]
    store.write("demo", "master_data", to_table("master_data", master), {}, partition="Account")
    result = store.sql("demo", "SELECT m.name, t.debit FROM trial_balance t JOIN master_data m "
                               "ON m.entity_id = t.account_id WHERE m.entity_type = ?", ["Account"])
    assert result.to_pylist() == [{"name": "Checking", "debit": Decimal("100.0000")}]


def test_read_current_of_empty_dataset(tmp_path):
    infos, table = SnapshotStore(tmp_path).read_current("demo", "general_ledger")
    assert infos == [] and table.num_rows == 0


def test_bad_partition_name(tmp_path):
    with pytest.raises(ValueError):
        SnapshotStore(tmp_path).write("demo", "trial_balance", to_table("trial_balance", tb_rows()), {},
                                      partition="../x")


def test_snapshots_written_before_a_new_column_still_read(tmp_path):
    import pyarrow.parquet as pq

    from yoraito_core.ledger import GENERAL_LEDGER

    store = SnapshotStore(tmp_path)
    row = {"tenant_id": "demo", "source_system": "quickbooks", "transaction_id": "1", "transaction_type": "Bill",
           "line_item_id": "7:0", "transaction_date": date(2026, 10, 1), "account_id": "7", "account_name": "Rent",
           "account_type": "Expense", "account_classification": "Expense", "debit": Decimal("10"),
           "credit": Decimal("0"), "amount": Decimal("10"), "currency": "USD", "entity_name": "Co",
           "is_deleted": False, "source_ref": "x"}
    old, _ = store.write("demo", "general_ledger", to_table("general_ledger", [row]), {}, partition="Accrual.2026-09")
    new, _ = store.write("demo", "general_ledger", to_table("general_ledger", [{**row, "transaction_id": "2"}]), {},
                         partition="Accrual.2026-10")
    # Rewrite the September file as an older version would have: without the column.
    path = store._path(old)
    pq.write_table(pq.read_table(path).drop(["account_classification"]), path)

    _, sep = store.read("demo", "general_ledger", old.snapshot_id)
    assert sep.schema.equals(GENERAL_LEDGER) and sep.column("account_classification").to_pylist() == [None]
    _, both = store.read_current("demo", "general_ledger")
    assert sorted(both.column("account_classification").to_pylist(), key=str) == ["Expense", None]
    counted = store.query("SELECT count(*) AS n, count(account_classification) AS c FROM t", "demo", "general_ledger")
    assert counted.to_pylist() == [{"n": 2, "c": 1}]
    assert store.sql("demo", "SELECT count(*) AS n FROM general_ledger").to_pylist() == [{"n": 2}]


# -- read-only SQL for queries from outside ----------------------------------------------------


def test_sql_readonly_reads_current_data(tmp_path):
    store = SnapshotStore(tmp_path)
    store.write("demo", "trial_balance", to_table("trial_balance", tb_rows()), {})
    result = store.sql_readonly("demo", "SELECT account_id, debit FROM trial_balance WHERE debit > ? ORDER BY 1",
                                [Decimal("60")])
    assert result.columns == ["account_id", "debit"]
    assert result.rows == [("35", Decimal("100.0000"))] and not result.truncated
    # A dataset with no data yet is an empty table, not an error.
    empty = store.sql_readonly("demo", "SELECT count(*) FROM general_ledger")
    assert empty.rows == [(0,)]


def test_sql_readonly_limit(tmp_path):
    store = SnapshotStore(tmp_path)
    store.write("demo", "trial_balance", to_table("trial_balance", tb_rows()), {})
    result = store.sql_readonly("demo", "SELECT * FROM trial_balance", limit=2)
    assert len(result.rows) == 2 and result.truncated


@pytest.mark.parametrize("sql", [
    "COPY (SELECT 1) TO 'out.csv'",
    "ATTACH 'other.duckdb'",
    "INSTALL httpfs",
    "SET enable_external_access=true",
    "PRAGMA version",
    "CREATE TABLE x AS SELECT 1",
    "SELECT 1; SELECT 2",
    "DELETE FROM trial_balance",
])
def test_sql_readonly_refuses_anything_but_one_select(tmp_path, sql):
    store = SnapshotStore(tmp_path)
    store.write("demo", "trial_balance", to_table("trial_balance", tb_rows()), {})
    with pytest.raises(ValueError, match="single read-only SELECT"):
        store.sql_readonly("demo", sql)


def test_sql_readonly_cannot_read_files(tmp_path):
    store = SnapshotStore(tmp_path)
    store.write("demo", "trial_balance", to_table("trial_balance", tb_rows()), {})
    store.write("other", "trial_balance", to_table("trial_balance", tb_rows("999.00")), {})
    other = next((tmp_path / "tenants" / "other" / "trial_balance").glob("*.parquet")).as_posix()
    with pytest.raises(Exception, match="(?i)permission|cannot access"):
        store.sql_readonly("demo", f"SELECT * FROM read_parquet('{other}')")


def test_sql_readonly_timeout(tmp_path):
    store = SnapshotStore(tmp_path)
    with pytest.raises(TimeoutError, match="stopped after 0.2 seconds"):
        store.sql_readonly("demo", "SELECT count(*) FROM range(100000000000)", timeout_seconds=0.2)
