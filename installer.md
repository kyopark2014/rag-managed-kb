# AWS Infrastructure Installer (Managed Knowledge Base)

`installer.py`는 Amazon Bedrock **Managed Knowledge Base**용 인프라를 boto3로 배포합니다.  
형식은 `rag-automation`과 같지만, OpenSearch/BDA/고객 관리 벡터 스토어 대신 **서비스 관리형** 구성을 사용합니다.

## 목차

1. [개요](#개요)
2. [설정값](#설정값)
3. [생성·재사용 리소스](#생성재사용-리소스)
4. [배포 순서](#배포-순서)
5. [실행 방법](#실행-방법)
6. [정리 (uninstaller)](#정리-uninstaller)

---

## 개요

### 주요 특징

- **Managed KB**: `type=MANAGED`, `embeddingModelType=MANAGED`
- **문서 ACL + per-user DS**: 업로드 시 `rag-managed-kb-{user}-s3` (`aclEnabled=true`) 생성
- **Global ACL**: `acl/rag-managed-kb-global-acl.json`
- **Smart Parsing**: 멀티모달 문서 파싱 (이미지/오디오/비디오 추출 활성화)
- **공유 스토리지 재사용**: `storage-for-rag-project-{account}-{region}`
- **공유 CloudFront 재사용**: `E3JDPI9KDXGKCH`
- **OpenSearch 미생성**: 벡터 스토어는 Bedrock가 관리
- **멱등성**: Managed KB / AgentCore 게이트웨이 재사용. 레거시 공유 `rag-managed-kb-s3`는 삭제

### Customer-managed (`rag-automation`)와의 차이

| 항목 | rag-automation | rag-managed-kb |
|------|----------------|----------------|
| KB 타입 | VECTOR + OpenSearch Serverless | MANAGED |
| 임베딩 | Titan Embed Text v2 (CUSTOM) | 서비스 관리형 (MANAGED) |
| 파서 | BEDROCK_DATA_AUTOMATION | SMART_PARSING |
| 벡터 스토어 | AOSS 직접 운영 | Bedrock 관리 |
| S3 / CloudFront | 프로젝트별 생성 가능 | 공유 리소스 재사용 |
| Retrieve 설정 | `vectorSearchConfiguration` | `managedSearchConfiguration` |

---

## 설정값

```python
project_name = "rag-managed-kb"
region = "us-west-2"
bucket_name = f"storage-for-rag-project-{account_id}-{region}"
EXISTING_CLOUDFRONT_DISTRIBUTION_ID = "E3JDPI9KDXGKCH"
AGENTCORE_WEBSEARCH_GATEWAY_NAME = "managed-agent"
```

문서 S3 URI: `s3://storage-for-rag-project-262976740991-us-west-2/docs/rag-managed-kb/`

---

## 생성·재사용 리소스

### 재사용 (공유)

| 리소스 | 식별자 |
|--------|--------|
| S3 | `storage-for-rag-project-262976740991-us-west-2` |
| CloudFront | `E3JDPI9KDXGKCH` → `https://d2o5dvd6brbwot.cloudfront.net` |
| AgentCore Gateway | `managed-agent` (없으면 생성) |

### 신규 생성

| 리소스 | 이름/설명 |
|--------|-----------|
| IAM Role | `role-knowledge-base-for-rag-managed-kb-us-west-2` |
| IAM Role | `role-agentcore-gateway-websearch-for-rag-managed-kb` |
| Knowledge Base | `rag-managed-kb` (`MANAGED` + managed embedding) |
| Data Source | **업로드 시** `rag-managed-kb-{user}-s3` (per-user + ACL) |
| Global ACL | `s3://…/acl/rag-managed-kb-global-acl.json` |
| S3 prefix | `docs/rag-managed-kb/{user}/` |

배포 결과는 `application/config.json`에 기록됩니다.

---

## 배포 순서

1. 공유 S3 버킷 확인 + `docs/rag-managed-kb/` prefix 보장
2. Knowledge Base IAM 역할 생성 (S3 Get/List + Bedrock Invoke)
3. AgentCore Web Search 게이트웨이 역할/게이트웨이 확보
4. Global ACL JSON 업로드 → Managed KB 확보 (공유 DS 제거; **per-user DS는 업로드 시**)
5. 기존 CloudFront 배포 조회 후 `sharing_url` 기록 (`acl_enabled`, `per_user_data_source`, `global_acl_uri`)

---

## 실행 방법

```bash
cd rag-managed-kb
python installer.py
```

성공 시 `application/config.json`에 `knowledge_base_id`, `data_source_id`, `sharing_url` 등이 채워집니다.

애플리케이션:

```bash
./run_local.sh
# 또는
uvicorn application.server:app --host 0.0.0.0 --port 8501
```

---

## 정리 (uninstaller)

공유 S3·CloudFront는 **삭제하지 않습니다**.

```bash
python uninstaller.py          # 확인 프롬프트
python uninstaller.py --yes    # 확인 생략
python uninstaller.py --yes --keep-docs   # S3 prefix 유지
python uninstaller.py --yes --delete-agentcore-gateway  # 공유 게이트웨이까지 삭제
```

삭제 대상: Managed KB, 데이터 소스, 프로젝트 IAM 역할, (선택) `docs/rag-managed-kb/` 객체.
