# Contributing

Thanks for your interest in improving this project!

1. Fork the repo and create a branch from `main`.
2. Set up a virtual environment:
   ```bash
   python -m venv .venv && source .venv/bin/activate
   pip install -r requirements.txt ruff
   ```
3. Make your change and test it against the **demo** environment (`KALSHI_ENV=demo`).
4. Run `ruff check .` before opening a pull request.
5. Open a PR and fill in the template.

Never include API keys, `.env` files, `.pem` files or local databases in a commit.
