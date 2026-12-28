# 채용공고 알리미

잡알리오(공공기관)·나라일터(정부기관)·연구기관 홈페이지를 하루 두 번 확인해서,
관심 기관의 **새 공고만** 메일로 보내 주고, 접수 중인 공고를 모은 **웹사이트**를 갱신합니다.
GitHub Actions에서 돌아가서 컴퓨터를 켜 둘 필요가 없고, 비용도 들지 않습니다.

```
jobwatch.py                     실제 동작하는 스크립트
config.toml                     기관 목록·필터·알림 방식 (주로 이 파일만 고치면 됨)
site_template.html              웹사이트 디자인 (공고 데이터는 실행할 때 채워짐)
requirements.txt                필요한 파이썬 패키지
.github/workflows/jobwatch.yml  하루 두 번 자동 실행 설정
seen.json                       (자동 생성) 이미 알린 공고 목록
```

## 1. 공공데이터포털 인증키 받기

1. [data.go.kr](https://www.data.go.kr) 회원가입 후 아래 **두 API에 각각** 활용신청합니다. 인증키는 계정당 하나지만 활용신청은 API마다 따로 해야 해서, 하나만 신청하면 다른 쪽은 계속 오류가 납니다.
   - `재정경제부_공공기관 채용정보 조회서비스` (잡알리오)
   - `인사혁신처_공공취업정보 조회 서비스` (나라일터)
2. 마이페이지 → 개발계정에서 **일반 인증키(Decoding)** 를 복사해 둡니다. 신청 직후엔 키가 반영될 때까지 시간이 걸리기도 합니다.

## 2. 메일 앱 비밀번호 만들기

**지메일**: Google 계정 → 보안 → 2단계 인증을 켠 뒤, "앱 비밀번호"를 만들면 16자리 비밀번호가 나옵니다. 평소 로그인 비밀번호로는 보낼 수 없습니다.

**네이버 메일**: 메일 환경설정 → POP3/SMTP 설정에서 SMTP 사용을 켜고, `config.toml`의 `smtp_host`를 `smtp.naver.com`으로 바꿉니다. 2단계 인증을 쓰는 계정이면 네이버 보안 설정에서 앱 비밀번호를 만들어 넣습니다.

## 3. GitHub에 올리기

1. GitHub에서 저장소를 새로 만듭니다. 웹사이트까지 쓰려면 **공개(Public)**, 메일만 받으려면 **비공개(Private)** 로 만드세요 (아래 "웹사이트 켜기" 참고).
2. 이 폴더의 파일을 모두 올립니다. `.github/workflows/jobwatch.yml`은 폴더 경로 그대로 있어야 동작합니다. (웹에서 올릴 때는 "Add file → Create new file"에서 파일 이름 칸에 `.github/workflows/jobwatch.yml`을 그대로 입력하면 폴더가 만들어집니다.)
3. 저장소 **Settings → Secrets and variables → Actions → New repository secret**에서 아래를 등록합니다.

| 이름 | 값 |
|---|---|
| `DATA_GO_KR_KEY` | 1단계의 일반 인증키(Decoding) |
| `SMTP_USER` | 보내는 메일 주소 |
| `SMTP_PASSWORD` | 2단계의 앱 비밀번호 |
| `MAIL_TO` | 받을 주소 (생략하면 보내는 주소로 옴, 쉼표로 여러 개 가능) |

4. **Actions** 탭 → "채용공고 알림" → **Run workflow**로 첫 실행을 해 봅니다. 실행 기록을 열면 "잡알리오: 공고 N건 확인" 같은 로그가 보입니다.

이후로는 매일 한국시간 오전 9시, 오후 6시쯤 자동으로 돕니다. 첫 실행 때는 지금 접수 중인 관심 기관 공고가 한꺼번에 오고, 그다음부터는 새로 올라온 것만 옵니다.

## 웹사이트 켜기

실행할 때마다 접수 중인 공고를 모은 페이지(마감 가까운 순, 검색·기관 필터, 새 공고·마감 임박 보기)가 만들어지고 GitHub Pages로 올라갑니다.

1. 무료 계정에서는 **공개 저장소만** GitHub Pages를 쓸 수 있습니다. 저장소가 비공개라면 Settings → General 맨 아래 Danger Zone → Change visibility에서 Public으로 바꿉니다. 공개해도 Secrets(인증키·비밀번호)는 보이지 않습니다. 다만 `config.toml`의 관심 기관 목록과 `seen.json`은 누구나 볼 수 있게 됩니다. 저장소를 비공개로 두고 싶다면 GitHub Pro(유료)가 필요합니다.
2. Settings → **Pages** → Build and deployment의 Source를 **GitHub Actions**로 고릅니다.
3. Actions 탭에서 Run workflow로 한 번 실행하면, 실행 결과 화면의 site 단계에 사이트 주소가 나옵니다. 보통 `https://내아이디.github.io/저장소이름/` 형태입니다. 휴대폰 홈 화면에 추가해 두면 앱처럼 쓸 수 있어요.

사이트 주소를 아는 사람은 누구나 볼 수 있지만, 공개된 채용공고만 담겨 있어 문제 될 내용은 없습니다. 사이트가 필요 없으면 워크플로 파일에서 `site:` 작업 전체와 "웹사이트 파일 준비" 단계를 지우세요. 그대로 두면 Pages를 켜기 전까지 site 단계가 실패로 표시됩니다(메일은 정상 발송).

## 4. 기관 바꾸기

`config.toml`의 `[[institution]]` 묶음을 추가·삭제하면 됩니다.

```toml
[[institution]]
name = "한국국방연구원"      # 메일에 표시될 이름
source = "alio"             # alio / gojobs / web
match = ["한국국방연구원"]   # 기관명이나 제목에 이 글자가 있으면 해당 (생략하면 name 사용)
title_any = ["연구"]        # (선택) 제목에 이 말이 있을 때만 알림
```

**홈페이지 기관**(아산정책연구원, 세종연구소 등)은 API가 없어서 `url`에 채용 게시판 주소를 직접 넣어야 합니다. 각 기관 홈페이지에서 채용 게시판을 열고 주소창의 주소를 복사해 넣으세요. 게시판 글 제목 중 "채용·모집·공고" 같은 말이 들어간 링크를 새 글로 인식하며, 처음 확인할 때는 기존 글을 알리지 않고 기억만 합니다.

## 5. 문제가 생기면

메일 하단의 "이번에 확인하지 못한 곳"이나 Actions 실행 기록에 원인이 적힙니다.

- **site 단계만 실패**: Settings → Pages의 Source가 GitHub Actions인지, 저장소가 공개인지 확인하세요.
- **SERVICE_KEY_IS_NOT_REGISTERED_ERROR / ACCESS_DENIED**: 해당 API에 활용신청을 했는지, 신청 직후라 아직 반영 전인지 확인하세요.
- **메일 로그인 실패**: 일반 비밀번호가 아니라 앱 비밀번호를 넣었는지 확인하세요.
- **나라일터 공고 제목이 이상하게 나옴**: 나라일터 API는 필드 이름이 공개 문서에서 잘 보이지 않아 후보 이름으로 찾고 있습니다. 내 컴퓨터에서 아래처럼 실행하면 실제 필드 이름이 출력되니, 다르면 `jobwatch.py` 위쪽의 `GOJOBS_FIELDS`에 추가하세요. 필수 파라미터가 더 필요하다고 나오면 공공데이터포털의 참고문서를 보고 `config.toml`의 `[gojobs.extra_params]`에 넣으면 됩니다.

  ```bash
  pip install -r requirements.txt
  export DATA_GO_KR_KEY="인증키"      # 윈도우는 set DATA_GO_KR_KEY=인증키
  python jobwatch.py --probe          # API 원본 응답 확인 (홈페이지 기관은 잡히는 링크 확인)
  python jobwatch.py --dry-run        # 보내지 않고 결과만 출력 (site/index.html은 만들어짐)
  ```
- **홈페이지 기관에서 링크가 0개**: 게시판이 자바스크립트로 그려지는 사이트라 이 방식으로 읽히지 않는 경우입니다. 그 기관은 하이브레인넷·진학프로 같은 연구직 채용 사이트의 관심기관 알림을 함께 쓰는 게 현실적입니다.

## 알림을 디스코드로 받고 싶다면

디스코드 채널 설정 → 연동 → 웹후크에서 URL을 만들어 `DISCORD_WEBHOOK_URL` secret으로 등록하고, `config.toml`에서 `method = "discord"`로 바꾸면 됩니다.

## 참고

- 파이썬 3.11 이상이 필요합니다 (GitHub Actions는 3.12로 돌아갑니다).
- 확인 주기를 바꾸려면 워크플로 파일의 `cron` 줄을 고치세요. 시간은 UTC 기준이라 한국시간에서 9시간을 빼서 적습니다.
- 홈페이지 확인은 하루 두 번, 게시판 한 페이지만 읽어서 사이트에 부담을 주지 않도록 했습니다.
