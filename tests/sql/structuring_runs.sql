-- 테스트 전용 DDL 사본. 원본은 BE prisma/migrations/20261219170931_structuring_runs_run_logs/migration.sql
-- (BE PR #9, feat 브랜치) — 아래는 원본 그대로 (ADR-004, ADR-012).
-- pipeline 운영 코드는 DDL을 실행하지 않는다. 이 파일은 테스트가 임시 DB에만 적용한다.
-- 선행: collection_runs.sql (enum collection_run_trigger).

-- CreateEnum
CREATE TYPE "structuring_run_status" AS ENUM ('estimating', 'awaiting_approval', 'queued', 'running', 'succeeded', 'failed', 'cancelled');

-- CreateTable
CREATE TABLE "structuring_runs" (
    "id" UUID NOT NULL DEFAULT gen_random_uuid(),
    "trigger" "collection_run_trigger" NOT NULL DEFAULT 'manual',
    "requested_by" TEXT,
    "status" "structuring_run_status" NOT NULL DEFAULT 'estimating',
    "options" JSONB NOT NULL DEFAULT '{}',
    "estimate" JSONB,
    "estimated_at" TIMESTAMPTZ(6),
    "approved_by" TEXT,
    "approved_at" TIMESTAMPTZ(6),
    "cancel_requested" BOOLEAN NOT NULL DEFAULT false,
    "requested_at" TIMESTAMPTZ(6) NOT NULL DEFAULT CURRENT_TIMESTAMP,
    "started_at" TIMESTAMPTZ(6),
    "finished_at" TIMESTAMPTZ(6),
    "heartbeat_at" TIMESTAMPTZ(6),
    "worker_id" TEXT,
    "progress" JSONB,
    "result" JSONB,
    "error" TEXT,

    CONSTRAINT "structuring_runs_pkey" PRIMARY KEY ("id")
);

-- CreateTable
CREATE TABLE "run_logs" (
    "id" BIGSERIAL NOT NULL,
    "run_kind" TEXT NOT NULL,
    "run_id" UUID NOT NULL,
    "seq" INTEGER NOT NULL,
    "at" TIMESTAMPTZ(6) NOT NULL DEFAULT CURRENT_TIMESTAMP,
    "level" TEXT NOT NULL,
    "message" TEXT NOT NULL,

    CONSTRAINT "run_logs_pkey" PRIMARY KEY ("id")
);

-- CreateIndex
CREATE INDEX "structuring_runs_requested_at_idx" ON "structuring_runs"("requested_at" DESC);

-- CreateIndex
CREATE UNIQUE INDEX "run_logs_run_kind_run_id_seq_key" ON "run_logs"("run_kind", "run_id", "seq");

-- 아래는 Prisma 스키마로 표현할 수 없어 손으로 추가한 부분 (tables.md 규칙, ADR-012).
-- 진행 중인 구조화 실행은 전체에서 1개. 동시에 들어온 요청 중 하나만 성공한다 (BE는 P2002 → 409 structuring_run_active).
CREATE UNIQUE INDEX "structuring_runs_single_active" ON "structuring_runs"((true)) WHERE "status" IN ('estimating', 'awaiting_approval', 'queued', 'running');

ALTER TABLE "run_logs" ADD CONSTRAINT "run_logs_run_kind_check" CHECK ("run_kind" IN ('collection', 'structuring'));
ALTER TABLE "run_logs" ADD CONSTRAINT "run_logs_level_check" CHECK ("level" IN ('info', 'warn', 'error'));
