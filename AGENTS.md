# DocuForge Project Conventions & Editions

## 1. Edition Naming (프로젝트 명칭 규칙)
이 프로젝트는 목적에 따라 두 가지 에디션으로 분리되어 운영됩니다. 에이전트는 대화 및 문서에서 아래 명칭을 정확히 구분하여 인식해야 합니다.

- **DocuForge Universal** (`c:\Users\hsshin1\Desktop\Personal\Antigravity\DocuForge`)
  - 본래 버전 (로컬 PC 독립 데스크톱 앱).
  - Windows 파일 다이얼로그(`tkinter`/`pywebview`), 외부/사내 LLM API 키 직접 연동, MS Word COM(`win32com`) 목차 자동 갱신, 로컬 폴더 저장(`workspaces/`, `outputs/`)을 사용합니다.
- **DocuForge HeyGC** (`c:\Users\hsshin1\Desktop\Personal\Antigravity\DocuForge-HeyGC`, slug: `docuforge`)
  - 사내 HeyGC 바이브 앱 플랫폼 배포용 웹 버전.
  - 브라우저 파일 업로드/다운로드, HeyGC SSO(`heygc.user`), 공용 DB/파일(`heygc.db`/`heygc.files`), 사내 기본 LLM(`heygc.llm.chat_raw`), 스캔 PDF/HWP OCR(`heygc.docs`)을 사용합니다.

> 사용자가 **"Universal"** 또는 **"본래 버전"**을 언급하면 `DocuForge` 폴더를 의미하고, **"HeyGC 버전"**을 언급하면 `DocuForge-HeyGC` 폴더를 의미합니다. 두 폴더의 데이터와 코드는 서로 섞이지 않도록 독립 관리합니다.

## 2. Template & Preset Policy (양식 정책)
- **프리셋 선택 기능은 두 에디션 모두에서 완전히 제거되었습니다.** (`presets.json` 및 4종 프리셋 선택 UI를 다시 만들지 마세요.)
- 문서 양식·목차·문체는 사용자가 첨부한 **모범 선례 문서(②)** 또는 **개정 대상 원본(③)**을 최우선 기준으로 따르며, 선례/원본이 없는 경우에만 `presets/gc_standard_report.docx` 기본 표준 양식 1종을 자동 적용합니다.
