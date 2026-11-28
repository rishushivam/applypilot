# ApplyPilot Filler (Chrome extension)

Fills job application forms in **your own Chrome** from your ApplyPilot profile. It runs only on a
page you click it on, shows every answer with a confidence score, fills only after you press
**Fill**, and never submits, never solves a captcha, never touches a password field.

## Set up (once)

1. Start the app: `uv run applypilot run`
2. Get the token: `uv run applypilot ext-token`
3. Chrome → `chrome://extensions` → turn on **Developer mode** → **Load unpacked** → pick this `extension/` folder.
4. Pin the extension. Open any job application and click the icon. The first time, it opens the ApplyPilot settings page (its own tab, so the job site never sees it): paste the token there and press **Save and test**.

## Tracking

Pressing the site's **Submit** on a page you opened the panel on records the application in the app
as `submitted_unconfirmed`: a click is not proof the site accepted it. Open **Needs me** in the web
app and answer "did it go through?" (**Yes, it was sent** / **No, it was not sent**). Only a real
click or keypress of yours counts; scripts on the page cannot trigger it. A posting the app already
tracks is never moved by the extension.

## Learning from you

When a question has no answer in your profile, you type it yourself on the page. When you press
the site's Submit (or use **Save my typed answers** in the panel), the answers you typed are kept
on this computer, so the same question is answered next time.

- Short answers (a number, a dropdown choice) are reused automatically next time (green).
- Long text answers come back only as a yellow suggestion to read first, never auto-filled.
- Never saved: personal or legal questions (age, visa, relatives, consent), things your profile
  already knows (name, email, links), and essays about one company ("Why do you want to work at X").
- Turn it off with the tick box in the panel. See what was learned with `uv run applypilot learned`,
  delete some with `uv run applypilot forget "python react"`.

## Dropdowns and fixed choices

A field that only accepts listed choices (a normal dropdown, radio buttons, tick boxes, or a styled
dropdown that opens a list) shows those same choices in the panel, so you can only pick a valid
one. For styled dropdowns the panel opens the list once to read it, then closes it. When it fills
one, it clicks the matching listed choice; a value that is not on the list is never typed in. A
search-as-you-type box (like a city search) has no fixed list, so it stays a text box.

## Embedded forms

Many company pages (MongoDB, for example) embed the real form from Greenhouse or Lever. For the
hosts in `host_permissions` the panel reads that form directly. For any other site Chrome keeps the
frame separate, so the panel says so and offers **Open the form on its own page**; click the icon
again there. `activeTab` alone cannot enter another site's frame, and I did not want an
all-websites permission for that.

## Every day

Open a job form, click the icon, check the yellow/red rows, press **Fill**, attach your resume,
solve the captcha, press the site's own **Submit**.

Confidence: green 80+ is ready, yellow is 65 (check it), red is blank and needs you. Anything you
change can be remembered (tick the box) so the same question is green next time. Sensitive
questions (age, ethnicity, visa, consent) come only from your saved fixed answers, never a model.

## What Google reviews (only if you ever publish to the Web Store)

Loading unpacked needs no review. If you publish, these are the parts a reviewer looks at, and why
this design is low-risk:

| Area | Where | Review view |
|---|---|---|
| Permissions | `manifest.json` | `activeTab` (one tab, only after a click), `scripting`, `storage`. No `<all_urls>`, no `tabs`, no `cookies`. |
| Host access | `manifest.json` `host_permissions` | Your own app (`127.0.0.1:8787`) and a short list of job-board hosts (Greenhouse, Lever, Ashby, Workday, SmartRecruiters, Workable). The list exists because `activeTab` cannot read a form that a company page embeds from another site (a cross-origin iframe, e.g. mongodb.com embedding Greenhouse). Code still runs only after a click. |
| Remote code | `scanner.js`, `panel.js`, `background.js` | None. No `eval`, no remote scripts: required by Manifest V3. |
| Data handling | `background.js` | Form labels and your answers go only to your own computer, never a third-party server. The privacy policy can say so in one line. |
| Single purpose | `manifest.json` description | One purpose: fill job forms from the user's own profile. |
| User consent | `panel.js` | Nothing runs until the icon is clicked; fill needs a second click. |

**Things that could draw a "no":**
- **Automation of a third-party site.** Mitigated: it is user-initiated, fills but never submits, and does not bypass captchas or bot checks. Keep it that way; adding auto-submit or captcha handling would be the likeliest rejection.
- **"Requires a local server" listing.** A store review cannot test it without your app. State this clearly in the listing and give reviewers a demo video.
- **Personal data.** Handles name, phone, resume text. Needs a privacy policy and a data-use disclosure ("collected: personal info; used only to fill forms; not sold or transferred").
- **Broadening permissions later** (all sites, `tabs`, `webRequest`) triggers a fresh, slower review and may disable the extension for existing users until they approve.
