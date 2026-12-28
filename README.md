# VentureMate AI — Complete Project

Pakistan ke small ventures ke liye AI business planner: plan generator,
multi-business budget, auto market updates, USD/PKR + KSE-100 live watch,
Launch Kit, aur English / Urdu language choice.

## VS Code mein chalane ke steps

1. Is folder ko VS Code mein kholein (File > Open Folder).
2. `.env.example` ki copy bana kar us ka naam sirf `.env` rakhein.
3. `.env` mein apni values paste karein:
   - `GEMINI_API_KEY=` ke baad apni Gemini key
   - `SECRET_KEY=` ke baad koi lambi random line
   - `ADMIN_EMAIL=` ke baad apni email (sirf yehi admin banegi)
   - `MONGODB_URI=` optional hai; khaali chhoda to SQLite chalega
4. Terminal mein packages install karein:
   `pip install -r requirements.txt`
5. Website chalayein:
   `python app.py`
6. Browser mein kholein: http://127.0.0.1:5000
7. Apni ADMIN_EMAIL wali email se register karein — aap admin ban jayengi.
   Agar account pehle se bana hai to: `python make_admin.py your-email@example.com`

## Folder structure

- `app.py` — backend (AI, budget, market, auto trends)
- `auth.py` — login, roles, admin panel, dashboard
- `make_admin.py` — apne account ko akela admin banana
- `templates/index.html` — saara frontend ek hi file mein (login + app + admin + CSS + JS)
- `.env` — aap ki secret keys (kabhi share na karein, git mein bhi nahi)

## Zaroori notes

- `.env`, `secret_key.bin` aur `ideas.db` kabhi kisi ko na bhejein.
- Agar keys kabhi share ho gayi hon to unhein rotate (nayi bana) lein.
- Market updates Dawn Business aur Profit ki headlines se automatically
  aati hain; USD/PKR aur KSE-100 bhi auto update hote hain.

## Single-file frontend
Saara HTML, CSS aur JavaScript ab ek hi file mein hai:
`templates/index.html` — login, main app aur admin panel teeno isi mein
hain. Alag templates ya static files nahi hain. Backend sirf `app.py`
aur `auth.py` hai.
