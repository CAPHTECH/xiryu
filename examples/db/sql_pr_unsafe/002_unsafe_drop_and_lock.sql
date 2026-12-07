-- Unsafe single-PR cutover: blocking index lock + unvalidated SET NOT NULL + premature DROP COLUMN
ALTER TABLE public.users ADD COLUMN contact_email VARCHAR(255);
CREATE UNIQUE INDEX idx_users_contact_email_blocking ON public.users (contact_email);
UPDATE public.users SET contact_email = email WHERE contact_email IS NULL;
ALTER TABLE public.users ALTER COLUMN contact_email SET NOT NULL;
ALTER TABLE public.users DROP COLUMN email;
