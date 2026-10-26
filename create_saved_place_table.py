import os
os.chdir(r'C:/Users/avvs6/OneDrive/Documents/tanmai/honneybunny/cabour')
from app import app, db
with app.app_context():
    db.create_all()
print('Database tables ensured (including SavedPlace).')
