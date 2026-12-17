-- 테스트 전용 DDL 사본. 원본은 BE prisma/migrations, 바뀌면 같이 갱신 (ADR-004).
-- 사본 기준: sejong-scholarship-BE feat/collection-runs (f348114)
--   prisma/migrations/20261217085245_collection_runs/migration.sql — 아래는 원본 그대로.
-- pipeline 운영 코드는 DDL을 실행하지 않는다. 이 파일은 테스트가 임시 DB에만 적용한다.

-- CreateEnum
CREATE TYPE "collection_run_trigger" AS ENUM ('manual', 'schedule');

-- CreateEnum
CREATE TYPE "collection_run_status" AS ENUM ('queued', 'running', 'succeeded', 'failed', 'cancelled');

-- CreateTable
CREATE TABLE "collection_runs" (
    "id" UUID NOT NULL DEFAULT gen_random_uuid(),
    "source" TEXT NOT NULL,
    "trigger" "collection_run_trigger" NOT NULL,
    "requested_by" TEXT,
    "status" "collection_run_status" NOT NULL DEFAULT 'queued',
    "options" JSONB NOT NULL DEFAULT '{}',
    "cancel_requested" BOOLEAN NOT NULL DEFAULT false,
    "requested_at" TIMESTAMPTZ(6) NOT NULL DEFAULT CURRENT_TIMESTAMP,
    "started_at" TIMESTAMPTZ(6),
    "finished_at" TIMESTAMPTZ(6),
    "heartbeat_at" TIMESTAMPTZ(6),
    "worker_id" TEXT,
    "progress" JSONB,
    "result" JSONB,
    "error" TEXT,

    CONSTRAINT "collection_runs_pkey" PRIMARY KEY ("id")
);

-- CreateTable
CREATE TABLE "collection_schedules" (
    "source" TEXT NOT NULL,
    "enabled" BOOLEAN NOT NULL DEFAULT false,
    "times" TEXT[] NOT NULL DEFAULT ARRAY['07:00', '19:00']::TEXT[],
    "options" JSONB NOT NULL DEFAULT '{"maxPages":1,"onlyNew":true}',
    "last_enqueued_at" TIMESTAMPTZ(6),
    "updated_at" TIMESTAMPTZ(6) NOT NULL DEFAULT CURRENT_TIMESTAMP,

    CONSTRAINT "collection_schedules_pkey" PRIMARY KEY ("source")
);

-- CreateIndex
CREATE INDEX "collection_runs_source_status_idx" ON "collection_runs"("source", "status");

-- CreateIndex
CREATE INDEX "collection_runs_requested_at_idx" ON "collection_runs"("requested_at" DESC);

-- 아래는 Prisma 스키마로 표현할 수 없어 손으로 추가한 부분 (tables.md 규칙).
-- 같은 source에 queued·running 실행은 최대 1개. 동시에 들어온 요청 중 하나만 성공한다 (BE는 P2002 → 409 RUN_IN_PROGRESS).
-- Prisma 6 `migrate diff`는 이 부분 인덱스를 무시한다 (2026-12-17 확인: 적용 후 diff 비어 있음).
CREATE UNIQUE INDEX "collection_runs_source_active_key" ON "collection_runs"("source") WHERE "status" IN ('queued', 'running');

-- 시드: 세종대 게시판 자동 실행 설정 (기본 꺼짐).
INSERT INTO "collection_schedules" ("source", "enabled", "times", "options", "updated_at")
VALUES ('sejong_board', false, ARRAY['07:00', '19:00']::TEXT[], '{"maxPages":1,"onlyNew":true}', CURRENT_TIMESTAMP)
ON CONFLICT ("source") DO NOTHING;
