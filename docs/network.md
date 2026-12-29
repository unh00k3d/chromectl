# Network traffic

Use `intercept` and `replay` only on systems that you may test.

## See it

```bash
chromectl watch example --max 10                               # one line per request, for 10 seconds
chromectl capture https://example.com --print 3                # whole requests and responses
chromectl capture https://api.github.com/ --type xhr --har out.har
chromectl capture --attach example --reload                    # a tab that is already open
```

`capture` lists each step of a redirect, with the headers and cookies that were really sent. It includes requests of
workers and frames, WebSockets and event streams. It ends when the page is quiet, or after `--max` seconds. A HAR file
opens in DevTools.

## Change it

```bash
chromectl intercept example --block '*doubleclick*' --max 10
chromectl intercept example --stub '*/api/me=fake.json' --status 200 --max 10
chromectl intercept example --header 'X-Test: 1' --max 10
```

It lasts as long as the command runs. Without `--max` that is until Ctrl-C. Work on the page from a second terminal
meanwhile.

## Send a request again

`replay` takes a request from Burp, from "Copy as cURL" or from a HAR file, and can change it on the way:

```bash
chromectl replay --burp req.txt
chromectl replay --curl req.sh
chromectl replay --har out.har --index 3
chromectl replay --burp req.txt --method PUT --set-header 'X-Role: admin' --body '{"admin":true}'
```

It has two engines:

- **raw** sends the request itself. You control every header and see redirects as they are. This is the default.
- **fetch** sends it from inside a tab, with that tab's session: `--attach example`. The browser sets some headers itself
  and hides redirects; `replay` tells you when that happens.

**Check access control.** Save two logins with [`auth save`](scripting.md#move-a-login), send one request as both, and
compare. The same answer for a user who should not see it is a finding:

```bash
chromectl replay --burp req.txt --as alice.json --vs bob.json
chromectl replay --har out.har --diff                          # against the recorded answer
```

## Record in the background

With the [daemon](scripting.md#the-daemon), a tab's requests can be recorded all the time, so that you can send one again
without having captured it first:

```bash
chromectl daemon start
chromectl --daemon buffer start example
chromectl --daemon buffer list
chromectl --daemon replay --last               # the latest request
chromectl --daemon replay --last 3 --as bob.json
chromectl --daemon buffer stop
```

The buffer keeps the requests, not the bodies of the answers.

## Download files

Headless Chrome drops downloads unless you ask for them:

```bash
chromectl download example --url https://site/report.pdf --dir ./out --wait 30
```
