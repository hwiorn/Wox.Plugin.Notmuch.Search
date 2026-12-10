# Wox.Plugin.Notmuch.Search

Search emails using [Notmuch](https://notmuchmail.org/) directly from [Wox](https://github.com/Wox-launcher/Wox).

## Features

- Search emails across multiple Notmuch profiles in parallel using the `notmuch` CLI
- Supports Notmuch query prefixes (`from:`, `to:`, `subject:`, `tag:`, `date:`, `body:`, etc.)
- Email body preview with metadata (Profile, Thread ID, From, Date, Tags)
- Open email as text, open email as PDF (via `wkhtmltopdf`), or copy thread ID

## Configuration

Configure `notmuch_config` in Wox plugin settings:

```json
{
  "notmuch-path": "",
  "wkhtmltopdf-path": "",
  "profiles": [
    {
      "profile": "Default",
      "notmuch-config": "~/.notmuch-config"
    }
  ]
}
```

## Development

```bash
make install
make lint
make test
make build
```
