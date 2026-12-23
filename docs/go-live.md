# Go-live pack: email, first real camera, privacy paperwork

Work through this in order. Anything in [square brackets] is for you to fill in. The privacy texts are drafts,
not legal advice: have your data protection officer (DPO) or a lawyer check them before use.

## 1. Email (simulated footage is fine for this)

1. Choose the sending account. For Gmail or Outlook use an **app password**, not your normal password.
2. In `.env` on your PC (never in the repo):

       VP_SMTP_HOST=[mail server, e.g. smtp.gmail.com]
       VP_SMTP_PORT=587
       VP_SMTP_SECURITY=starttls
       VP_SMTP_USER=[sending address]
       VP_SMTP_PASSWORD=[app password]
       VP_SMTP_FROM=[sending address]
       VP_EMAIL_ALERTS_TO=[approved recipients, comma separated]
       VP_EMAIL_REPORT_TO=[leave empty until alerts work]

3. `docker compose up -d`, then press **Send test message** in the console.
4. Check the inbox (and spam folder). If it says LAST SEND FAILED, run `docker compose logs vpatrol`.

## 2. Before the first real camera (all must be ticked)

- [ ] Site owner's written approval (name, date, which cameras).
- [ ] Purpose written down (section 4).
- [ ] Notice put up at the entrances and near the camera (section 5).
- [ ] Retention period agreed and set in `VP_RETENTION_DAYS`.
- [ ] List of who may sign in to the console and who receives alerts.
- [ ] Camera register row completed for this camera (section 3).
- [ ] Telegram, email and AI descriptions: decide for each whether it stays on for real footage. Telegram and
      email copy pictures to outside services, where retention does not delete them.
- [ ] Demo logins removed, strong admin password, console reachable only on your own network.

Then follow README "Real cameras" for **one** camera. Afterwards capture new reference pictures, redraw its zones,
and watch one patrol round yourself. To disconnect: empty its `VP_CAMn_URL` and run `docker compose up -d`.

ONVIF movement is a **separate** approval (register column "May move"). Try it with someone watching the camera,
outside patrol hours. See README "Real PTZ".

## 3. Camera approval register

| Camera | Location | What it can see | Approved by | Date | May view | May move (PTZ) | Review by |
|---|---|---|---|---|---|---|---|
| cam1 | [ ] | [ ] | [ ] | [ ] | [yes/no] | [yes/no] | [ ] |

## 4. Purpose and data handling (draft)

**Purpose:** security patrol of [site]: to notice conditions such as a person in a restricted area or a view that
has changed, and to keep a record of patrol rounds. Not for attendance, performance monitoring or identifying people.

| What is stored | Where | How long |
|---|---|---|
| Patrol snapshots | the PC running the system | [30] days; pictures of open alerts until closed |
| Frigate detection pictures | same PC | 7 days |
| Alerts, AI descriptions, audit log (text, user names) | same PC | **kept until manually removed** (retention does not delete these) |
| Alert messages with pictures | Telegram / email accounts of recipients | until the recipient deletes them |

Note that AI descriptions are text about what is in the picture, so they may describe people.

**Access:** [names and roles]. **Requests from people who were recorded** go to [DPO name and contact].
**If pictures are lost or seen by the wrong person:** tell [DPO] the same day; they decide on notification.

## 5. Site notice (draft)

> **CCTV in operation**
> This area is monitored by cameras and automated patrol checks for security purposes.
> Images may be recorded and reviewed by authorised staff, and alerts may be sent to them.
> By entering, you are notified of this collection.
> Operator: [organisation]. Questions: [DPO contact].

## 6. Old secrets in git history (before the repo goes public)

History holds two files, `frigate/.jwt_secret` and `deploy/frigate/.jwt_secret`: Frigate's sign-in signing key
from the simulation setup. No `.env`, token or camera password files were found by file name (contents of other
files were not scanned).

1. Replace the key on any PC that ran the stack: stop it, delete `deploy/frigate/.jwt_secret`, start it again.
2. For a public copy, the simplest safe choice is a **new repository with a single fresh commit**, keeping this
   private one as it is. Rewriting this repo's history instead needs a force push and is not reversible.

Not done yet: nothing is rewritten or published without your decision.
