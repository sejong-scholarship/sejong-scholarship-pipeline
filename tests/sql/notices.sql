-- 테스트 전용 DDL 사본. 원본은 BE prisma/migrations, 바뀌면 같이 갱신 (ADR-004).
-- 사본 기준: docs tech/erd/tables.md 계약 (notices · scholarship_records · enum 3종).
-- BE 마이그레이션(feat/notices-auth)이 아직 push되지 않아 계약대로 썼다 — BE 마이그레이션과 대조 필요.
-- pipeline 운영 코드는 DDL을 실행하지 않는다. 이 파일은 테스트가 임시 DB에만 적용한다.
-- (collection_schedules는 collection_runs.sql 사본에 있다. kosaf_api 시드는 아래에 같이 둔다.)

-- CreateEnum
CREATE TYPE "notice_type" AS ENUM ('application', 'result', 'payment', 'other');

-- CreateEnum
CREATE TYPE "notice_status" AS ENUM ('collected', 'structured', 'failed', 'published', 'hidden');

-- CreateEnum
CREATE TYPE "structured_by" AS ENUM ('llm', 'admin');

-- CreateTable
CREATE TABLE "notices" (
    "id" UUID NOT NULL DEFAULT gen_random_uuid(),
    "source" TEXT NOT NULL,
    "source_id" TEXT NOT NULL,
    "url" TEXT,
    "title" TEXT NOT NULL,
    "organization" TEXT,
    "posted_at" TIMESTAMPTZ(6),
    "notice_type" "notice_type" NOT NULL,
    "body_text" TEXT NOT NULL,
    "attachments" JSONB NOT NULL DEFAULT '[]',
    "content_hash" TEXT NOT NULL,
    "status" "notice_status" NOT NULL DEFAULT 'collected',
    "status_reason" TEXT,
    "needs_review" BOOLEAN NOT NULL DEFAULT false,
    "current_record_id" UUID,
    "first_seen_at" TIMESTAMPTZ(6) NOT NULL DEFAULT CURRENT_TIMESTAMP,
    "fetched_at" TIMESTAMPTZ(6) NOT NULL,
    "updated_at" TIMESTAMPTZ(6) NOT NULL DEFAULT CURRENT_TIMESTAMP,

    CONSTRAINT "notices_pkey" PRIMARY KEY ("id")
);

-- CreateTable
CREATE TABLE "scholarship_records" (
    "id" UUID NOT NULL DEFAULT gen_random_uuid(),
    "notice_id" UUID NOT NULL,
    "version" INTEGER NOT NULL,
    "record" JSONB NOT NULL,
    "structured_by" "structured_by" NOT NULL,
    "model" TEXT,
    "created_by" TEXT,
    "created_at" TIMESTAMPTZ(6) NOT NULL DEFAULT CURRENT_TIMESTAMP,

    CONSTRAINT "scholarship_records_pkey" PRIMARY KEY ("id")
);

-- CreateIndex
CREATE UNIQUE INDEX "notices_source_source_id_key" ON "notices"("source", "source_id");

-- CreateIndex
CREATE INDEX "notices_status_idx" ON "notices"("status");

-- CreateIndex
CREATE INDEX "notices_posted_at_idx" ON "notices"("posted_at" DESC);

-- CreateIndex
CREATE UNIQUE INDEX "scholarship_records_notice_id_version_key" ON "scholarship_records"("notice_id", "version");

-- AddForeignKey
ALTER TABLE "notices" ADD CONSTRAINT "notices_current_record_id_fkey" FOREIGN KEY ("current_record_id") REFERENCES "scholarship_records"("id") ON DELETE SET NULL ON UPDATE CASCADE;

-- AddForeignKey
ALTER TABLE "scholarship_records" ADD CONSTRAINT "scholarship_records_notice_id_fkey" FOREIGN KEY ("notice_id") REFERENCES "notices"("id") ON DELETE RESTRICT ON UPDATE CASCADE;

-- BE 20261217104711_auth_hardening: 공고는 자기 공고의 구조화 결과만 가리킬 수 있다
CREATE UNIQUE INDEX "scholarship_records_id_notice_id_key" ON "scholarship_records"("id", "notice_id");
ALTER TABLE "notices" ADD CONSTRAINT "notices_current_record_same_notice_fkey" FOREIGN KEY ("current_record_id", "id") REFERENCES "scholarship_records"("id", "notice_id") ON DELETE NO ACTION ON UPDATE NO ACTION;

-- 시드 (tables.md 2주차): 한국장학재단 API 자동 실행 설정, 기본 꺼짐.
INSERT INTO "collection_schedules" ("source", "enabled", "times", "options", "updated_at")
VALUES ('kosaf_api', false, ARRAY['06:00']::TEXT[], '{}', CURRENT_TIMESTAMP)
ON CONFLICT ("source") DO NOTHING;
