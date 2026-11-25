import sqlite3

conn = sqlite3.connect("quant_trades.db")
c = conn.cursor()

c.execute("SELECT name FROM sqlite_master WHERE type='table'")
tables = [r[0] for r in c.fetchall()]

for t in tables:
    if t == 'sqlite_sequence': continue
    print(f"\n=== TABLE: {t} ===")
    c.execute(f"PRAGMA table_info({t})")
    cols = [col[1] for col in c.fetchall()]
    print("Cols:", cols)
    c.execute(f"SELECT * FROM {t} ORDER BY rowid DESC LIMIT 5")
    rows = c.fetchall()
    for row in rows:
        print("  ", row)
