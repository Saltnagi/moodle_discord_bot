import argparse
import csv
import json
import os
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config
import research


def export_research_csv(db_path: str, out_dir: str, since: str | None = None) -> tuple[int, int]:
    """DBを読み取り専用で開き、agreed ユーザーのみの events.csv と consent.csv を出力する。"""
    os.makedirs(out_dir, exist_ok=True)
    uri = f"file:{Path(db_path).resolve()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    try:
        consent_rows = conn.execute(
            "SELECT user_id, status, version, decided_at FROM research_consent WHERE status = 'agreed'"
        ).fetchall()
        agreed_pids = {research.compute_pid(r[0]): r for r in consent_rows}

        consent_path = os.path.join(out_dir, "consent.csv")
        with open(consent_path, "w", newline="", encoding="utf-8-sig") as f:
            writer = csv.writer(f)
            writer.writerow(["pid", "status", "version", "decided_at"])
            for pid, (_, status, version, decided_at) in sorted(agreed_pids.items()):
                writer.writerow([pid, status, version, decided_at])

        query = "SELECT pid, ts_utc, platform, event_type, detail FROM events"
        params: list = []
        if since:
            query += " WHERE ts_utc >= ?"
            params.append(since)
        query += " ORDER BY ts_utc ASC"

        raw_events = conn.execute(query, params).fetchall()
        filtered_events = []
        detail_keys: set[str] = set()
        for pid, ts_utc, platform, ev_type, detail_raw in raw_events:
            if pid not in agreed_pids:
                continue
            try:
                d = json.loads(detail_raw) if detail_raw else {}
            except Exception:
                d = {}
            detail_keys.update(d.keys())
            filtered_events.append((pid, ts_utc, platform, ev_type, d))

        sorted_keys = sorted(detail_keys)
        events_path = os.path.join(out_dir, "events.csv")
        with open(events_path, "w", newline="", encoding="utf-8-sig") as f:
            writer = csv.writer(f)
            writer.writerow(["pid", "ts_utc", "platform", "event_type", *sorted_keys])
            for pid, ts_utc, platform, ev_type, d in filtered_events:
                row = [pid, ts_utc, platform, ev_type]
                for k in sorted_keys:
                    val = d.get(k, "")
                    if isinstance(val, list):
                        val = json.dumps(val, ensure_ascii=False)
                    row.append(val)
                writer.writerow(row)

        return len(filtered_events), len(agreed_pids)
    finally:
        conn.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="研究用データのCSVエクスポート（agreedユーザーのみ）")
    parser.add_argument("--out", default="export", help="出力先ディレクトリ")
    parser.add_argument("--since", default=None, help="開始日時（YYYY-MM-DD 等）")
    parser.add_argument("--db", default=config.DB_FILE, help="SQLite DBパス")
    args = parser.parse_args()

    ev_count, user_count = export_research_csv(args.db, args.out, args.since)
    print(f"エクスポート完了: 同意ユーザー {user_count} 件 / イベント {ev_count} 件 -> {args.out}")


if __name__ == "__main__":
    main()
