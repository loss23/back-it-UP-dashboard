# SmartFox Den dashboard

Formerly back-it-UP. The site address, database and repo keep the old name so connected PCs carry on working.

A private website that shows every PC running SmartFox Den and can start or stop backups from anywhere.
It runs on Cloudflare: one Worker and one D1 database.

## Put it online

You need Node.js and a Cloudflare account. In this folder:

1. `npm install`
2. `npx wrangler login`
3. `npx wrangler d1 create back-it-up`, then paste the id it prints into `wrangler.jsonc`.
4. `npx wrangler d1 migrations apply back-it-up --remote`
5. `npx wrangler deploy`. It prints the dashboard's address.
6. `npx wrangler secret put SETUP_KEY`. Make up a long key (12 characters or more).
7. Open the dashboard and use that key to make the first administrator account. Keep the key somewhere safe: after that it can only reset an administrator's password.

If signing in fails with a "limit exceeded" error, the free Workers plan may be too small for password checking. The paid plan fixes it.

## Accounts

Administrators add people under **Accounts**. Each gets a one-time link to choose their own password.

| Role | May do |
| --- | --- |
| Viewer | Look |
| Technician | Also start and stop backups, change the daily time and how long old versions are kept, and add PCs |
| Administrator | Also remove PCs, set alerts and manage accounts |

**Forgot password?** on the sign-in page tells the administrators (under Accounts, and in your alerts chat) that
someone needs a reset link. An administrator can also reset their own password there with the setup key. Lost the key
too? Run `npx wrangler secret put SETUP_KEY` again, or replace it in Cloudflare.

**Two-step sign-in:** each person turns it on under their name, with any authenticator app. Administrators can require
it for everyone under **Alerts**, and can turn it off for someone who lost their phone. With it on, a person can stay
signed in on a device for 30 days. Resetting an administrator's password with the setup key also turns it off for them.

A viewer or technician can be limited to one client. They then see only that client's PCs and cannot add PCs.

For more protection, put Cloudflare Access in front of the site too.
Protect the whole site, but add a Bypass rule for `/api/enroll` and `/api/sync`, because the PCs use those.

## Add PCs

Press **Add computers** to make a code for a client. On each PC open SmartFox Den, press **Dashboard...** and enter the
address and code. Only administrators of the PC can do this.

## Put it on your phone

Open the dashboard in your phone's browser and press **Install app**. On iPhone it shows the steps (Share, then
Add to Home Screen). It opens full screen like any app. Nothing about your PCs is saved on the phone.

For notifications, open it and press **Turn on**, or go to **Me**. Each person turns them on for their own phone, and
hears only about the clients their account can see. On iPhone, add it to the home screen first. The keys for sending
are made automatically, so there is nothing to set up.

## Monthly reports

Press **Monthly report** beside a client's name, choose the month, and print it or save it as a PDF. People whose account
is limited to one client can open that client's report themselves.

## What the dashboard can do to a PC

Start or stop a backup, change the daily time, change how long old versions are kept (at least 7 days), install an
update, and confirm that unusual changes were expected. It cannot read files, see file names, restore, delete, run
anything else, or change what is backed up or where to. The PC enforces this list itself, whatever the website sends,
and only installs updates that carry SmartFox's signature.

PCs check in once a minute, and every 10 seconds during a backup. Installed with the setup program, the app is a
Windows service and can be managed whenever the PC is on. The Windows app is in [agent](agent/README.md).

## Try it locally

Put `SETUP_KEY="some-long-key"` in a file named `.dev.vars`, then run
`npx wrangler d1 migrations apply back-it-up --local` and `npx wrangler dev`.
