"""Make one registered account the only admin of VentureMate.

Usage:
    python make_admin.py your-email@example.com

If no email is given, ADMIN_EMAIL from the environment / .env is used.
The account must already be registered on the website. Every other
admin is demoted back to a normal user, so there is exactly one admin.
"""
import os
import sqlite3
import sys

email = (sys.argv[1] if len(sys.argv) > 1 else os.getenv("ADMIN_EMAIL", "")).strip().lower()
if not email:
    print("Usage: python make_admin.py your-email@example.com")
    raise SystemExit(1)

db_path = os.getenv("DB_PATH", "ideas.db")
connection = sqlite3.connect(db_path)
connection.row_factory = sqlite3.Row
user = connection.execute("SELECT id, name FROM users WHERE email = ?", (email,)).fetchone()
if not user:
    print(f"No registered account found for {email}. Register on the website first, then run this again.")
    raise SystemExit(1)

connection.execute("UPDATE users SET role = 'user' WHERE role = 'admin' AND email != ?", (email,))
connection.execute("UPDATE users SET role = 'admin', status = 'active' WHERE email = ?", (email,))
connection.commit()
print(f"Done! {user['name']} ({email}) is now the only admin.")
