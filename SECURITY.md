# Security Policy

## Supported Versions

| Version | Supported |
|---------|-----------|
| 1.0.0   | :white_check_mark: |

## Reporting a Vulnerability

Please do not open public issues for security vulnerabilities. Email the maintainer with details.

## Security Practices

- **No committed secrets.** `.env`, `backend/.env`, and `frontend/.env` are gitignored.
- **Django SECRET_KEY** must be set via environment; `.env.example` uses clearly-marked placeholder values.
- **CORS and CSRF origins** driven by environment variables, not hardcoded.
- **Rate limiting** enabled for anonymous and classify paths.
- **MongoDB client** uses retry/backoff and bounded pool settings.
- **Graceful degradation** — API falls back to bundled dataset when MongoDB is unavailable.

## Scope

NyaySaathi is a multilingual legal guidance platform. It provides procedural guidance only — it does not replace formal legal advice. No personal legal data is stored beyond what users submit through the API.