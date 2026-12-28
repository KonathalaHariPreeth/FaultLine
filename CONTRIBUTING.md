# Contributing to FaultLine

Thanks for your interest in contributing to **FaultLine**!

## Development Setup

```bash
git clone [https://github.com/KonathalaHariPreeth/FaultLine.git](https://github.com/KonathalaHariPreeth/FaultLine.git)
cd FaultLine
python -m venv .venv
# Windows: .venv\Scripts\activate | macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
pip install -e .
```

## Running Tests

```bash
pytest -v
```

## Pull Request Guidelines

1. Branch off `main` (`feat/your-feature` or `fix/your-fix`).
2. Keep PRs focused and include tests for new behavior or bug fixes.
3. Ensure `pytest -v` passes locally before opening a PR.
