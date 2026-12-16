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

## Restore files

Open a PC and press **Restore files**. Choose the newest backup or an earlier one, then a folder or file. The PC puts
it in a new folder, `C:\Restored files <date and time>`, so nothing is overwritten. Only administrators can open that
folder. If what you restored came from one person's user folder, that person can open and copy it too, but not change it.
Delete the folder when you are done.

Files themselves never pass through the dashboard. While you look through a backup, the PC sends the names in the folder
you opened, and those lists are deleted within about an hour. The path of anything you restore stays in the list of sent commands.
Viewers cannot do this. Needs SmartFox Den 1.4.0.

## One encrypted file

With **Keep the backup in one compressed file with a password** ticked in the Windows app, a PC's whole backup is one file,
`<computer>.den`, instead of a folder. Each backup adds only what changed. Every kept date can be restored exactly.

- The password is set on the PC and never sent here. The PC keeps the key, so backups and restores on that PC need no
  password. On any other PC you need it. **Without the password nobody can open the file.**
- To restore when a PC is gone: install SmartFox Den on any PC, press **Restore**, choose the `.den` file and type the password.
- Changing an existing PC to one file starts a new, complete backup beside the old folder. Delete the folder after testing
  a restore.
- The file changes with every backup, so services that sync files to the cloud would upload it again and again. Leave it out.

## Restore tests and early warnings

Each PC restores up to 200 random files once a week after a good backup, compares them with the originals where those
have not changed, and deletes the copies. The result is on the PC's page and in the monthly report. Damaged copies are
made again by the next backup.

The dashboard also warns when the backup drive is nearly full (less than 10% or 50 GB free, whichever is smaller) and
when Windows says that a drive is failing. Many USB drives and all network drives do not report their health, so no
warning does not prove that those are fine.

## Tickets by email

Under **Alerts > Tickets by email**, an administrator can have the dashboard email a ticket system, such as Vision at
IT@smartfox.us, when a backup or restore test fails, a PC is overdue, a drive is failing or nearly full, or files change the way ransomware changes them. Each problem gets
one ticket, sent within 15 minutes. If it is fixed and comes back later, it gets a new one. Use **Save and send a test** first.

The password or client secret is stored encrypted with `SETUP_KEY`. If you change `SETUP_KEY`, type it in again.

### Microsoft 365

This lets the dashboard send from one mailbox, with nobody's password.

1. Make a mailbox to send from, for example a shared mailbox called den@smartfox.us. Use a different address from the
   one tickets go to.
2. In the Microsoft Entra admin center, open **App registrations > New registration**, name it SmartFox Den and register
   it. Copy the **Directory (tenant) ID** and **Application (client) ID**.
3. Under **Certificates & secrets**, make a client secret and copy its **Value**. Note when it expires: tickets stop
   on that day until you enter a new one.
4. Do not add the Mail.Send permission in Entra. That would let the app send as everyone in the company.
5. Open the same app under **Enterprise applications** and copy its **Object ID**. It is not the one in App registrations.
6. In Exchange Online PowerShell, with your own values:

   ```powershell
   Connect-ExchangeOnline
   New-ServicePrincipal -AppId APPLICATION_ID -ObjectId OBJECT_ID -DisplayName "SmartFox Den"
   New-ManagementScope -Name "SmartFox Den mailbox" -RecipientRestrictionFilter "PrimarySmtpAddress -eq 'den@smartfox.us'"
   New-ManagementRoleAssignment -App APPLICATION_ID -Role "Application Mail.Send" -CustomResourceScope "SmartFox Den mailbox"
   Test-ServicePrincipalAuthorization -Identity APPLICATION_ID -Resource den@smartfox.us
   ```

   The last line should show **InScope: True**. Run it for another mailbox too, which should show False.
7. Enter the two IDs and the secret in the dashboard. Microsoft can take up to two hours to let the app send.

### Another mail server

Enter its name, port, sign-in name and password. The server must offer encryption (TLS). For Microsoft 365 use the steps
above instead, because Microsoft is retiring sign-in by password for sending mail.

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
