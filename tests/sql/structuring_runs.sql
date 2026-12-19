-- 테스트 전용 DDL 사본 (구조화 실행 + 실행 로그, ADR-012). 원본은 BE prisma/migrations (병행 작성 중) —
-- 계약(docs·contract) 기준으로 썼다. BE 마이그레이션이 push되면 대조해 같이 갱신 (ADR-004).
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

-- CreateIndex
CREATE INDEX "structuring_runs_requested_at_idx" ON "structuring_runs"("requested_at" DESC);

-- 동시에 진행 중인 구조화 실행은 전체에서 1개 (Prisma로 표현 불가 — 마이그레이션 SQL에 직접).
CREATE UNIQUE INDEX "structuring_runs_single_active" ON "structuring_runs" ((true)) WHERE "status" IN ('estimating', 'awaiting_approval', 'queued', 'running');

-- CreateTable (수집·구조화 공용 실행 로그, FK 없음)
CREATE TABLE "run_logs" (
    "id" BIGSERIAL NOT NULL,
    "run_kind" TEXT NOT NULL,
    "run_id" UUID NOT NULL,
    "seq" INTEGER NOT NULL,
    "at" TIMESTAMPTZ(6) NOT NULL DEFAULT CURRENT_TIMESTAMP,
    "level" TEXT NOT NULL,
    "message" TEXT NOT NULL,

    CONSTRAINT "run_logs_pkey" PRIMARY KEY ("id"),
    CONSTRAINT "run_logs_run_kind_check" CHECK ("run_kind" IN ('collection', 'structuring')),
    CONSTRAINT "run_logs_level_check" CHECK ("level" IN ('info', 'warn', 'error'))
);

-- CreateIndex
CREATE UNIQUE INDEX "run_logs_run_kind_run_id_seq_key" ON "run_logs"("run_kind", "run_id", "seq");
