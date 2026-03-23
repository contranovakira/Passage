# Sorcery Trade Lab

Minimal mobile-friendly web app for building both sides of a card trade and comparing value.

## Local run

```bash
python3 app.py --web --host 127.0.0.1 --port 8000
```

Open `http://127.0.0.1:8000`.

## Deployment-ready config

The app supports these environment variables:

- `PORT`: web port for hosted environments
- `HOST`: bind host, defaults to `127.0.0.1`
- `CARD_DB_PATH`: optional override for the card catalog JSON path

By default, the app loads `card_db.json` from the project root.

## Render

This repo includes `render.yaml`, so a simple Render deploy is:

1. Push this repo to GitHub.
2. Create a new Render Web Service from the repo.
3. Render should detect `render.yaml` automatically.
4. Wait for the first deploy, then open the generated URL on your phone.

## Other hosts

Any host that can run a Python web process should work with:

```bash
pip install -r requirements.txt
python3 app.py --web --host 0.0.0.0 --port $PORT
```
