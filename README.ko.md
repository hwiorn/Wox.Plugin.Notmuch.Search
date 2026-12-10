# Wox.Plugin.Notmuch.Search

[Wox](https://github.com/Wox-launcher/Wox)에서 [Notmuch](https://notmuchmail.org/) CLI를 사용해 이메일을 검색하는 플러그인입니다.

## 주요 기능

- 여러 Notmuch 프로필을 병렬로 검색 (`notmuch` 명령어 실행)
- Notmuch 쿼리 접두사 지원 (`from:`, `to:`, `subject:`, `tag:`, `date:`, `body:` 등)
- 이메일 본문 및 메타데이터(Profile, Thread ID, From, Date, Tags) 미리보기
- 이메일 열기, PDF로 열기(`wkhtmltopdf`), Thread ID 복사 액션 지원

## 설정

Wox 플러그인 설정의 `notmuch_config`에 JSON 형식으로 입력합니다:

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

## 개발

```bash
make install
make lint
make test
make build
```
