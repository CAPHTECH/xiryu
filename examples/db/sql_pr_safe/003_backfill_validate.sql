-- Phase 2 (Backfill & Online Validate): runs after v1 -> v1_dual rolling deploy completes
UPDATE public.users
   SET contact_email = email
 WHERE contact_email IS NULL;

ALTER TABLE public.users
    ADD CONSTRAINT chk_users_contact_email_nn
    CHECK (contact_email IS NOT NULL) NOT VALID;

ALTER TABLE public.users VALIDATE CONSTRAINT chk_users_contact_email_nn;
ALTER TABLE public.users ALTER COLUMN contact_email SET NOT NULL;
ALTER TABLE public.users ALTER COLUMN email DROP NOT NULL;
