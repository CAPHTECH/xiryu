-- Phase 1 (Expand): add nullable contact_email and build unique index concurrently
SET lock_timeout = '2s';
SET statement_timeout = '30s';

ALTER TABLE public.users ADD COLUMN contact_email VARCHAR(255);
CREATE UNIQUE INDEX CONCURRENTLY idx_users_contact_email ON public.users (contact_email);
