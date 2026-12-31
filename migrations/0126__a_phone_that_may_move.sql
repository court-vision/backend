-- Migration 0126: which phones may change a team (the Backboard row "iPhone app in React Native").
--
-- Until now the app's key only reads. A key may also move when its sign-in came back through the address of the
-- website that iOS gives to our app alone. One that came back through the app's scheme, which any app can claim,
-- never may: so every key there is now stays as it is, and so does one that the build before this one hands out.
--
-- usr.app_sign_ins.may_move: the code was sent to that address. usr.cv_tokens.may_move: the key such a code was
-- traded for. A terminal's token has routes of its own (core/cv_tokens.py), and this says nothing of them.

ALTER TABLE usr.app_sign_ins ADD COLUMN IF NOT EXISTS may_move boolean NOT NULL DEFAULT false;
ALTER TABLE usr.cv_tokens ADD COLUMN IF NOT EXISTS may_move boolean NOT NULL DEFAULT false;
