"""Screen a closed, checkpointed SQLite backup for historical paper oversells, read-only."""

import argparse
import sqlite3
from contextlib import closing
from pathlib import Path


def review(backup: Path) -> list[tuple[str, str, str, float]]:
    """List negative cumulative balances, not a verdict on splits or imported lots."""
    path = backup.resolve(strict=True)
    if any(Path(str(path) + suffix).exists() for suffix in ("-wal", "-journal")):
        raise ValueError("请使用已关闭且已完成检查点的独立数据库备份")
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as conn:
        return conn.execute("""
            WITH ledger AS (
              SELECT t.portfolio_id, t.asset, t.tm,
                     SUM(t.shares*t.side) OVER (
                        PARTITION BY t.portfolio_id, t.asset ORDER BY t.tm, t.rowid
                        ROWS UNBOUNDED PRECEDING) AS balance
              FROM trades t JOIN portfolios p ON p.portfolio_id=t.portfolio_id
              WHERE p.kind='sim' AND t.side IN (1,-1)
            ) SELECT * FROM ledger WHERE balance < -0.000001
        """).fetchall()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("backup", type=Path)
    rows = review(parser.parse_args().backup)
    for portfolio, symbol, stamp, balance in rows:
        print(portfolio, symbol, stamp, balance)
    print(f"{len(rows)} 条负余额线索；请核实期初仓位、复权与历史完整性，不自动修账。")
    return int(bool(rows))


if __name__ == "__main__":
    raise SystemExit(main())
