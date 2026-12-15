# Contributing to NyaySaathi

## How to contribute

1. Open an issue to discuss the change before writing code.
2. Fork the repo and create a branch from `main`.
3. Make your change, with tests.
4. Run `python manage.py check` and `python manage.py test`.
5. Open a pull request against `main`.

## Development setup

```bash
git clone https://github.com/Aryan41211/Nyaysaathi.git
cd Nyaysaathi
cd backend
python -m venv venv
venv\Scripts\activate   # Windows
source venv/bin/activate   # Linux/macOS
pip install -r requirements.txt
cp .env.example .env
python manage.py migrate
python manage.py runserver

cd ../frontend
npm install
npm run dev
```