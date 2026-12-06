# Amazon Bedrock Managed Knowledge Base를 이용한 RAG 구현

## 개요

Amazon Bedrock **Managed Knowledge Base**는 인제스트·임베딩·벡터 스토어·리랭킹·멀티모달 파싱을 AWS가 대신 운영하는 완전 관리형 RAG 프리미티브입니다. 이 프로젝트는 `rag-automation`과 동일한 FastAPI + React Agent UI 형식을 따르되, Customer-managed(OpenSearch + BDA) 대신 **Managed KB + Smart Parsing + Managed Embedding**을 사용합니다.

사용자는 UI에서 파일을 업로드하면 공유 S3(`docs/rag-managed-kb/`)에 저장되고, Knowledge Base sync 시 Smart Parsing으로 파싱·청킹·임베딩됩니다. Agent 채팅에서는 MCP `kb-retrieve`가 `Retrieve` API(`managedSearchConfiguration`)로 검색합니다.

## 목차

1. [개요](#개요)
2. [시스템 아키텍처](#시스템-아키텍처)
3. [프로젝트 구조](#프로젝트-구조)
4. [Managed Knowledge Base](#managed-knowledge-base)
5. [Smart Parsing 한계와 실제 예](#smart-parsing-한계와-실제-예) — [Bedrock vs Context](#bedrock-retrieve-vs-aws-context-agenticretrieve)
6. [설치 및 실행](#설치-및-실행)
7. [참고 문서](#참고-문서)

## 시스템 아키텍처

```mermaid
flowchart TB
  subgraph UI["React SPA + FastAPI (server.py)"]
    SKUI[Skill / MCP / RAG Upload]
    CHAT[Agent Chat SSE]
  end

  subgraph LLM["Amazon Bedrock"]
    BR[Bedrock Runtime]
  end

  subgraph Chat["chat.py"]
    GC[get_chat / ChatBedrock]
    RET[retrieve]
    RAG[get_rag_prompt]
  end

  subgraph LangGraphStack["LangGraph Agent"]
    RLA[run_langgraph_agent]
    SG[StateGraph ReAct]
    MCPC[MultiServerMCPClient]
  end

  subgraph MCPServers["MCP Servers"]
    KB[kb-retrieve]
    AWS[aws_documentation]
    WF[web_fetch]
    TE[text_extraction]
  end

  subgraph ManagedKB["Bedrock Managed Knowledge Base"]
    SP[Smart Parsing]
    ME[Managed Embedding]
    MS[Managed Vector Store]
    MR[Managed Reranker]
  end

  subgraph Storage["Shared Storage"]
    S3[(S3 storage-for-rag-project-...)]
    CF[CloudFront E3JDPI9KDXGKCH]
  end

  SKUI -->|upload| S3
  S3 -->|sync| SP
  SP --> ME --> MS
  CHAT --> RLA --> MCPC --> KB
  KB -->|Retrieve + managedSearchConfiguration| MS
  MS --> MR
  S3 --> CF
```

### 공유 인프라

| 리소스 | 값 |
|--------|-----|
| S3 | `storage-for-rag-project-262976740991-us-west-2` |
| Docs prefix | `docs/rag-managed-kb/` |
| S3 URI | `s3://storage-for-rag-project-262976740991-us-west-2/docs/rag-managed-kb/` |
| CloudFront | `E3JDPI9KDXGKCH` (`https://d2o5dvd6brbwot.cloudfront.net`) |

## 프로젝트 구조

```
rag-managed-kb/
├── README.md
├── requirements.txt
├── run_local.sh
├── Dockerfile
├── installer.py               # Managed KB + 공유 S3/CloudFront 재사용
├── installer.md
├── uninstaller.py             # KB/역할만 삭제 (공유 리소스 보존)
└── application/
    ├── server.py
    ├── api/
    ├── web/
    ├── services/rag_service.py
    ├── chat.py
    ├── langgraph_agent.py
    ├── mcp_config.py
    ├── mcp_retrieve.py        # managedSearchConfiguration + managed reranker
    ├── mcp_server_retrieve.py
    ├── utils.py
    └── config.json
```

## Managed Knowledge Base

### Customer-managed 대비

| 항목 | Managed (본 프로젝트) | Customer-managed (`rag-automation`) |
|------|----------------------|-------------------------------------|
| 스토어 | Bedrock 자동 스케일 | OpenSearch Serverless 직접 운영 |
| 임베딩 | `embeddingModelType=MANAGED` | Titan Embed Text v2 |
| 파서 | Smart Parsing | BDA (`BEDROCK_DATA_AUTOMATION`) |
| 검색 | 항상 hybrid + managed reranker | HYBRID/SEMANTIC 선택 |
| Retrieve 설정 | `managedSearchConfiguration` | `vectorSearchConfiguration` |
| `RetrieveAndGenerate` | 미지원 → `AgenticRetrieveStream` 사용 | 지원 |

### installer가 구성하는 기본값

- KB: `type=MANAGED`, `embeddingModelType=MANAGED`
- Data source: Managed S3 connector, inclusion prefix `docs/rag-managed-kb/`
- Parsing: `SMART_PARSING` + image/audio/video extraction ENABLED
- Chunking: 서비스 기본(built-in)
- 메타데이터: `{file}.metadata.json`의 `owner`(STRING_LIST)로 사용자 스코프 필터

### 질의 (Retrieve)

```json
{
  "retrievalConfiguration": {
    "managedSearchConfiguration": {
      "numberOfResults": 5,
      "rerankingModelType": "MANAGED",
      "filter": {
        "listContains": { "key": "owner", "value": "<user_id>" }
      }
    }
  }
}
```

## Smart Parsing 한계와 실제 예

Managed KB는 `SMART_PARSING`만 지원합니다(Customer-managed의 `BEDROCK_DATA_AUTOMATION` / `BEDROCK_FOUNDATION_MODEL`은 사용 불가). 스캔·이미지 위주 PDF에서는 텍스트 레이어가 없어 페이지를 이미지로 보고 추출하는데, **한국어 OCR/추출 품질이 자주 낮아** Agent가 “참고 문서의 텍스트 추출 품질이 낮다”고 답하는 경우가 많습니다.

### 관측된 증상

| 증상 | 설명 |
|------|------|
| OCR 깨짐 | 한글·표·기호가 의미 없는 영문/기호 문자열로 치환 |
| 이미지 경로 | Retrieve 메타에 `_media_type: image` — 페이지가 이미지로 파싱됨 |
| 빈/숫자만 있는 청크 | 본문 대신 `"77"`, `"85"` 같은 값만 남음 |
| 영문 분석 래퍼 | 원문 대신 `<analysis>…<image_type>Screenshot…` 요약이 청크로 저장 |
| 수치 질의 실패 | 보험료·가입연령 등 표 수치가 청크에 거의 없음 |

업로드·sync·Retrieve 자체는 성공해도, **청크 텍스트가 부실하면** RAG 답변 품질이 떨어집니다. `MULTI_MODAL_EMBEDDINGS`는 파싱을 건너뛰고 원본을 임베딩하는 경로라, 이런 “텍스트 추출 품질” 문제를 해결하지 않습니다.

### 실제 예 1 — 보일러 에러코드 PDF (`error_code.pdf`)

질의: `보일러 에러 코드 A294`  
Retrieve는 hit 하지만 청크 앞부분이 OCR 잡음입니다.

```text
THY lotivlo - AAA00 Hn olo AA vtc - AGG6 lo AHA ivto - AGGS 777 H]] 11 LLO - AGG2 YYY
- AGG1 lo YOU - A508 12726 111 - A495 10 +3 - 1991 A399 - THE ol 4442 bhAbh lotto
- A998 =h H]] FCHY lotto by - A999 7hish H]] olo - A A294 - TO OF 4442 bhAth H]] …
```

코드 번호(`A294`, `A508` 등)는 일부 남아 검색은 되지만, 원인·조치 문장은 원문을 그대로 읽기 어렵습니다. Agent는 깨진 청크를 보고 “OCR이 깨진 부분이 많다”고 한계를 고지합니다.

### 실제 예 2 — 삼성 인터넷정기보험 PDF (스캔본)

질의: `보험료 납입연체 해지`  
메타데이터: `_media_type: image`, `_excerpt_page_number: 14`  
청크는 원문 전사가 아니라 **이미지 분석 래퍼** 형태입니다.

```text
<analysis>
  <image_type> Screenshot from a user manual or informational document
    - specifically a text-based informational section with instructional content
  </image_type>
  <title> 05 보험료 납입연체 및 보험계약의 해지
    (Insurance Premium Payment Default and Contract Termination) </title>
  <caption> Section 05 explaining the conditions and procedures related to
    insurance premium payment defaults and contract termination … </caption>
  <extraction>
    - Section number: 05
    - Main heading in Korean: "보험료 납입연체 및 보험계약의 해지" …
```

제목 한글은 잡히지만, 본문·표·수치는 영문 caption/extraction 위주라 **정확한 보험료·가입연령**까지 확인하기 어렵습니다. UI에서도 다음과 같은 안내가 자주 나옵니다.

> 다만 참고 문서의 텍스트 추출 품질이 낮아(스캔 이미지라 OCR이 깨진 부분이 많음)
> 정확한 보험료·가입연령 수치까지는 확인이 어려운 점, 미리 말씀드립니다

### Bedrock Retrieve vs AWS Context AgenticRetrieve

동일 Managed KB(`BTIOGQQUUE`)를 **직접 Retrieve**와 **aws-context `AgenticRetrieve`**로 비교해도, **저장된 청크 텍스트는 같습니다.** Context가 OCR을 고치는 것이 아니라, 깨진/요약된 청크를 LLM이 다시 정리해 답이 더 읽기 좋아 보일 수 있습니다.

| 문서 | 청크 상태 | Bedrock Retrieve | Context AgenticRetrieve |
|------|-----------|------------------|-------------------------|
| 삼성 인터넷정기보험 (스캔) | `_media_type: image`, `<analysis>` 래퍼, 한글 비율 ~1–10% | hit + 영문/부분 한글 extraction | 납입최고 14일·유예 7일·부활 3년 등 **한국어 요약은 가능**. 금액·요율 등 표 수치는 여전히 부재 |
| 보일러 `error_code.pdf` | OCR 잡음(`THY lotivlo…`), 한글 비율 **0%** | hit + `A294` 코드만 잔존 | **원인·조치 확인 불가** — Context도 동일 한계를 고지 |

요점:

1. **보험 PDF처럼** Smart Parsing이 이미지 분석으로 제목·기간 등 키포인트를 남긴 경우 → Context 답이 “잘 읽힌 것처럼” 보일 수 있음 (청크 품질 자체는 미해결)
2. **보일러 PDF처럼** OCR이 거의 전면 깨진 경우 → Context도 우회 불가
3. Glue SQL(`businfo_parquet` 등) 성공은 **구조화 데이터 경로**라 OCR 이슈와 무관

상세·재현은 `aws-context`의 `context_agentic_retrieve` / Bedrock `Retrieve`(`managedSearchConfiguration`)로 동일 질의를 비교하면 됩니다.

### 완화 방법

1. **텍스트 선택 가능한 PDF**로 변환한 뒤 업로드 (가장 효과적)
2. 사전 OCR(고품질) 후 텍스트 PDF/문서로 재업로드
3. 텍스트 추출 품질이 중요한 워크로드는 Customer-managed KB + BDA/FM 파서(`rag-automation` 등) 검토
4. Smart Parsing 옵션은 `parsingStrategy` 외 모델/프롬프트 튜닝이 없고, 이미지·오디오·비디오 추출 ENABLE/DISABLE과 청킹 정도만 조절 가능
5. aws-context `AgenticRetrieve`는 **답변 UX를 개선할 수 있지만 OCR/청크 품질을 대체하지 않음** — 위 1–3이 근본 대응

## 설치 및 실행

### 1. 인프라

```bash
cd rag-managed-kb
python installer.py
```

생성/재사용 상세는 [`installer.md`](./installer.md) 참고.

### 2. 앱 실행

```bash
./run_local.sh
# 또는
uvicorn application.server:app --host 0.0.0.0 --port 8501
```

### 3. 사용 흐름

1. UI에서 User ID 설정 후 문서 업로드 → S3 `docs/rag-managed-kb/{user}/`
2. Knowledge Base sync (업로드 시 자동 트리거)
3. Agent 채팅에서 MCP RAG retrieve로 질의

### 4. 정리

```bash
python uninstaller.py --yes
```

공유 S3·CloudFront는 삭제하지 않습니다. 프로젝트 prefix만 비웁니다.

## 참고 문서

- [Amazon Bedrock Knowledge Bases](https://docs.aws.amazon.com/bedrock/latest/userguide/knowledge-base.html)
- [Build a managed knowledge base](https://docs.aws.amazon.com/bedrock/latest/userguide/kb-build-managed.html)
- [Create a managed knowledge base](https://docs.aws.amazon.com/bedrock/latest/userguide/kb-managed-create.html)
- [Customize ingestion (Smart Parsing)](https://docs.aws.amazon.com/bedrock/latest/userguide/kb-managed-customize-ingestion.html)
- [Native multimodal processing](https://docs.aws.amazon.com/bedrock/latest/userguide/kb-managed-native-multimodal.html) — `MULTI_MODAL_EMBEDDINGS` (텍스트 OCR 대체 아님)
- [Amazon S3 managed connector](https://docs.aws.amazon.com/bedrock/latest/userguide/kb-managed-ds-s3.html)
- [Query managed KB](https://docs.aws.amazon.com/bedrock/latest/userguide/kb-test-retrieve.html)
- [Managed query configuration](https://docs.aws.amazon.com/bedrock/latest/userguide/kb-managed-test-config.html)
