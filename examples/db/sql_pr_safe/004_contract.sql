-- Phase 3 (Contract): drop legacy column after v1_dual -> v2 rolling deploy completes
ALTER TABLE public.users DROP COLUMN email;
