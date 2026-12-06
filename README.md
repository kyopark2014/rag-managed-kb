# Amazon Bedrock Managed Knowledge Base를 이용한 RAG 구현

## 개요

Amazon Bedrock **Managed Knowledge Base**는 인제스트·임베딩·벡터 스토어·리랭킹·멀티모달 파싱을 AWS가 대신 운영하는 완전 관리형 RAG 프리미티브입니다. 이 프로젝트는 `rag-automation`과 동일한 FastAPI + React Agent UI 형식을 따르되, Customer-managed(OpenSearch + BDA) 대신 **Managed KB + Smart Parsing + Managed Embedding**을 사용합니다.

사용자는 UI에서 파일을 업로드하면 공유 S3(`docs/rag-managed-kb/`)에 저장되고, Knowledge Base sync 시 Smart Parsing으로 파싱·청킹·임베딩됩니다. Agent 채팅에서는 MCP `kb-retrieve`가 `Retrieve` API(`managedSearchConfiguration`)로 검색합니다.

## 목차

1. [개요](#개요)
2. [시스템 아키텍처](#시스템-아키텍처)
3. [프로젝트 구조](#프로젝트-구조)
4. [Managed Knowledge Base](#managed-knowledge-base)
5. [설치 및 실행](#설치-및-실행)
6. [참고 문서](#참고-문서)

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
- [Amazon S3 managed connector](https://docs.aws.amazon.com/bedrock/latest/userguide/kb-managed-ds-s3.html)
- [Query managed KB](https://docs.aws.amazon.com/bedrock/latest/userguide/kb-test-retrieve.html)
- [Managed query configuration](https://docs.aws.amazon.com/bedrock/latest/userguide/kb-managed-test-config.html)
