---
title: "Alert mail through Microsoft 365 without a password"
description: "Send notification e-mails through Microsoft 365 with an app registration instead of a mailbox password: Entra ID, Exchange, Settings, errors and limits."
---

**🌐 [Türkçe](../tr/kilavuz/alert-mail.md) · [English](alert-mail.md)**

# Alert mail through Microsoft 365

Microsoft 365 turns password sign-in for SMTP off, step by step from the end of January 2027
([Features](features.md#notifications) has the dates). Since 3.13.0 ser2netweb can send its
notification e-mails without a password: an **app** registered in your organization's Microsoft
Entra ID gets a short-lived access token and signs in to `smtp.office365.com` with it, as one
mailbox.

You need a Microsoft 365 administrator once (for the app's consent and for Exchange Online
PowerShell), and a mailbox to send from; a shared mailbox such as `alerts@contoso.com` will do.

## 1. Register the app

In the [Microsoft Entra admin center](https://entra.microsoft.com):

1. **Entra ID → App registrations → New registration**: any name, *Accounts in this
   organizational directory only*, no redirect URI.
2. From the app's **Overview**, note the **Application (client) ID** and the **Directory
   (tenant) ID**.
3. **API permissions → Add a permission → APIs my organization uses → Office 365 Exchange
   Online → Application permissions**: tick **SMTP.SendAsApp**, add it, then **Grant admin
   consent**.
4. **Certificates & secrets → New client secret**: copy its **Value** now (it is shown once; the
   *Secret ID* is something else), and note when it expires.

## 2. Allow the app one mailbox

The permission alone lets the app send as nobody: Exchange must know the app and allow it the
mailbox. Under **Entra ID → Enterprise applications**, open the app and copy its **Object ID**
(not the one shown under App registrations: with that one the sign-in fails). Then, in Exchange
Online PowerShell:

```powershell
Install-Module -Name ExchangeOnlineManagement
Connect-ExchangeOnline -Organization <tenant ID>

New-ServicePrincipal -AppId <application ID> -ObjectId <object ID of the enterprise application>
Get-ServicePrincipal | Format-List   # its Identity: for the next line
Add-MailboxPermission -Identity "alerts@contoso.com" -User <Identity> -AccessRights FullAccess

# SMTP sign-in (Authenticated SMTP) on for this mailbox
Set-CASMailbox -Identity "alerts@contoso.com" -SmtpClientAuthenticationDisabled $false
```

The app can send only as the mailboxes allowed this way. Organizations with Entra ID's
**security defaults** have SMTP sign-in switched off altogether, for apps too: there, use a
webhook (Teams, for example) or a mail relay instead.

## 3. Enter it in ser2netweb

*Settings → Notifications → E-mail* (admins):

| Field | Value |
|---|---|
| **To** | the recipients |
| **From** | the mailbox: `alerts@contoso.com`, or `Gateway <alerts@contoso.com>` |
| **Send by** | *Microsoft 365 without a password* |
| **Tenant ID** | the directory (tenant) ID, or a domain of the organization |
| **Client ID** | the application (client) ID |
| **Client secret** | the secret's value |

Then *Save and send a test*. The settings of the mail server used before stay stored: choosing
*Mail server (SMTP)* again brings them back.

ser2netweb needs to reach `login.microsoftonline.com` (HTTPS, 443; through the proxy in the
`HTTPS_PROXY` environment variable if there is one) and `smtp.office365.com` (port 587, directly).

## When it doesn't work

The test's message says what Microsoft answered; `all.log` has the original text.

| Message | What to do |
|---|---|
| the client secret has expired | create a new secret in the app registration and enter it |
| the client secret is wrong | enter the secret's *Value*, not its *Secret ID* |
| no app with this client ID, no organization with this tenant ID | compare both IDs with the app's *Overview* |
| the mail server did not let the app send as this mailbox | one of the steps above is missing: admin consent for `SMTP.SendAsApp`, the service principal (with the *enterprise application's* object ID), the mailbox permission, Authenticated SMTP; a change can take a while to reach every Microsoft server |
| SMTP sign-in is switched off | `Set-CASMailbox` above, or the organization's security defaults |

**The secret ends.** Microsoft gives every client secret an end date, and ser2netweb can't
read it: put a reminder in your calendar. After it no e-mail goes out; the log says so, and a
webhook set next to the e-mail still gets every event.

## Good to know

- The client secret is kept in `config.json` like the SMTP password, never shown again, and
  sent only to `login.microsoftonline.com`; the token stays in memory (about an hour) and goes
  only to `smtp.office365.com`. Both connections check the server's certificate.
- The mail is sent as the mailbox under *From*; another sender address is not supported.
- Microsoft 365's worldwide service only: Microsoft doesn't describe this sign-in for its
  national clouds (US Government, China).
- Not supported yet: sending through Microsoft Graph (which works with security defaults on).
  Not supported: certificates instead of a client secret, and Google Workspace.
- Going back to 3.12 or earlier: those versions don't know these settings and use the mail
  server's, which may be empty: enter a mail server or a webhook there.

Microsoft's own pages:
[SMTP with OAuth](https://learn.microsoft.com/exchange/client-developer/legacy-protocols/how-to-authenticate-an-imap-pop-smtp-application-by-using-oauth),
[Authenticated SMTP](https://learn.microsoft.com/exchange/clients-and-mobile-in-exchange-online/authenticated-client-smtp-submission).

---

**Next:** [Change history](change-history.md) · **Related:** [Notifications](features.md#notifications) · [Content alerts](content-alerts.md) · [Configuration & state files](configuration.md)
