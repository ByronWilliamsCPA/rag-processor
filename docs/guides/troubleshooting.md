---
title: "Troubleshooting"
schema_type: common
status: published
owner: core-maintainer
purpose: "Explain each message and status a user can see, and what to do about it."
tags:
  - guide
  - usage
---

Find what you see on the screen below. Messages are quoted as they appear. Words like `name`,
`N` or `SIZE` stand for a value that changes. To learn how the page works, read the
[User Guide](user-guide.md).

Sections: [signing in](#signing-in-and-the-top-of-the-page),
[choosing files](#when-you-choose-files), [upload errors](#when-you-click-upload-files),
[refused files](#why-a-file-was-refused), [waiting](#queued-or-processing-for-a-long-time),
[failed files](#failed-files), [incomplete results](#incomplete-results),
[status panel](#status-panel-and-batch-page), [retry and download](#retry-and-download),
[history](#recent-batches), [status box](#backend-api-status-box) and
[what to send your operator](#what-to-send-your-operator).

"Your operator" means the person or team who runs this service for you.

## Signing in and the top of the page

- **You cannot get past the Cloudflare sign-in page**

  That page is run by Cloudflare Access, not by this application. Ask your operator to check
  that your account is allowed in.

- **"Loading..."**

  The page is asking who you are. If it stays, reload the page.

- **A red message with a Reload page button**

  The page could not find out who you are. The message says why:

  - "Cannot reach the server. Check your connection, then reload the page."
  - "Too many requests. Wait a minute, then reload the page." See
    [too many requests](#connection-and-server-problems).
  - "The server is not available. Reload the page in a few minutes." Tell your operator if it
    continues.
  - "You do not have access. Ask your operator."
  - "Could not check your sign-in. Reload the page." If it stays, tell your operator.

- **"Not authenticated"** with a **Sign in** button

  You are not signed in. Click **Sign in**.

- **"Authentication required. Please log in."**

  Your sign-in ran out during an upload. Reload the page, sign in, choose the files again and
  upload them. Check **Recent batches** first, because part of the upload may have arrived.

- **"You are signed out. Reload the page to sign in again."**

  Shown in **Recent batches**, on a batch page or in the status panel, also after you click a
  download or **Retry** button there. Your sign-in ran out. Reload the page.

## When you choose files

These appear in a red box before anything is sent. The other files you chose are still selected.

- **"name: this file type is not supported"**

  The file ending is not on the [list of accepted types](user-guide.md#accepted-types).
  Convert the file, for example to PDF.

- **"name: this file is SIZE. Files over 90 MB cannot be uploaded."**

  Split the file, or compress the recording, and choose the smaller files.

- **"name: this file is SIZE. PDF and image files over 50 MB cannot be processed."**

  Split the PDF, or save the image at a lower resolution. The numbers in the message can differ
  if your operator changed the limits.

## When you click Upload Files

These appear in a red box. If only some requests failed, each line starts with "Not uploaded:"
and names the files, for example "Not uploaded: a.pdf, b.pdf, c.pdf and 2 more." followed by
the reason. The files that did arrive are listed in the green box. The others stay selected.

**Click Retry without removing files or changing the priority.** The server can then recognise
the repeat and not store the files twice. This works only while background processing is on,
and for 24 hours. If in doubt, look at **Recent batches** before you upload the files again.

### Connection and server problems

- **"No answer from the server, so it may already have these files. Check your connection and try
  again. Removing a file or changing the priority first can upload them twice."**

  The connection broke, or the upload took more than five minutes. Check **Recent batches**.
  If the batch is not there, click **Retry**. On a slow connection, upload fewer files at once.
  If it happens again, reload the page, because your sign-in may have run out.

- **"The first attempt is still running. Wait a moment, then try again."**

  The server is still working on your first try. Wait, then click **Retry**.

- **"The service lost track of this upload, so it did not queue anything. Send it again."**

  Something went wrong on the server, and none of these files were taken. Click **Retry**. If it
  happens again, tell your operator.

- **Several parts of the page fail at once, or "Too many requests. Wait a minute, then try
  again."**

  The server limits how many requests can come from one network address in a short time.
  Over the limit, an upload, a download, **Retry** and **Recent batches** show that message,
  and the top of the page shows "Too many requests. Wait a minute, then reload the page."
  Live status only says "Could not get the latest status".
  Wait a minute, then reload the page or click the button again.

- **"The service is not reachable right now. Try again in a few minutes."** or
  **"The backend is not available"**

  The server is down or restarting. Try again later. Tell your operator if it continues.

- **"The server had a problem and did not take the upload. Try again in a few minutes."**

  Try again later. If it continues, tell your operator the time.

- **"The service is not available right now, so the upload was not started. Try again in a
  few minutes."**

  The server cannot reach its database. **Backend API Status** shows
  **Uploads Unavailable**. Wait, then click **Retry**. Tell your operator if it continues.

- **"Your upload could not be queued for processing, so the files were not kept. Upload them
  again in a few minutes."**

  The files stay selected. Click **Retry** later. Tell your operator if it continues.

- **"Authentication service unavailable"**

  The server cannot check sign-ins at the moment. Try again in a few minutes.

### Problems with what you sent

- **"No valid files uploaded: name: reason; name: reason"**

  Every file was refused, so there is no batch. Look up each reason under
  [Why a file was refused](#why-a-file-was-refused). Fix or remove those files. **Retry** does
  not help while the files are unchanged.

- **"Upload is too large: Upload has N files; the maximum is M"** or
  **"Upload is too large: Upload exceeds the maximum total size of NMB"**

  The page keeps to your operator's limits, so this usually means that they changed after you
  opened the page, or that the page could not get them. The page now reads them again, so click
  **Retry**: the files are divided to fit. If it is refused again, check **Recent batches** for
  parts that already arrived, then reload the page, choose the other files and upload them.

- **"The upload is too large"** or **"File(s) too large"**

  The request was too big for a server on the way. Upload fewer files at once.

- **"Cross-origin request refused"**

  You are using an address the service does not accept. Use the address your operator gave you.

- **"The server did not accept the upload. Reload the page and try again."**

  Reload the page, choose the files again and upload. Tell your operator if it continues.

- **"Upload failed"**

  Something unexpected went wrong in the page. Reload it and try again.

## Why a file was refused

After an upload, refused files are listed under **Files not accepted** as "name: reason". The
other files were uploaded. If all of them were refused, you see "No valid files uploaded"
instead. A refused file is not stored and does not appear in the batch.

- **"File is empty"**

  The file has no content. Check it on your computer.

- **"File type 'TYPE' is not allowed"**

  The content of the file is not an accepted type, whatever its ending says. For example,
  `application/zip` means a ZIP file, and `application/octet-stream` means unknown content.
  For damaged content the type named can be surprising, such as `image/x-tga`. Open the file
  in its own program and save or export it again.

- **"PDF is password-protected. Remove the password and upload it again."**

  Save a copy without a password, for example with your PDF viewer's print-to-PDF option.

- **"PDF is damaged and cannot be read. Export it again and upload the new file."**

  Make a new PDF from the original document. A `.txt`, `.md` or `.csv` file that only mentions
  `%PDF-` is read as text. One that holds a PDF itself is treated as a PDF, so give it the ending
  `.pdf`, or remove the pasted PDF code from your note.

- **"PDF has no pages"**

  Export the document again and check that it has pages.

- **"PDF is too complex to analyze. Split it into smaller files, or print it to a new PDF, and
  upload it again."**

  Do what the message says.

- **"This file is SIZE MB. PDF and image files over 50 MB cannot be processed."**

  Split the PDF, or save the image at a lower resolution.

- **"This file is SIZE MB. Audio and video files must be smaller than N MB to be processed."**

  Cut the recording into parts, or save it in a smaller format.

- **"This recording lasts TIME. Audio and video files longer than 4 hours cannot be processed."**

  Cut the recording into parts that are each under the limit, and upload those. Saving it in a
  smaller format does not help, because its length counts, not its size. The limit can differ if
  your operator changed it. A video counts too, since its sound is transcribed.

## After a successful upload

- **"Successfully uploaded N file(s)"**

  The server has the files. Follow them in the status panel below the upload box.

- **"Successfully uploaded N file(s) (M file(s) rejected)"**

  Some files were refused. See **Files not accepted** and
  [Why a file was refused](#why-a-file-was-refused).

- **"The files were sent in N parts because of their size. Each part is a batch of its own."**
  The message can also say "because of their number" or "because of their number and size", or
  give no reason.

  Nothing is wrong. You get one batch for each part. One request takes at most 100 files and
  90 MB, or less if your operator set lower limits. No reason is given when the parts come from
  sending a failed upload again together with files you added.

- **"The files were stored, but background processing is turned off on this server. They will not
  be processed now."**

  The first line of the green box then says "Successfully uploaded N file(s). Background
  processing is turned off, so the files are stored but will not be processed", and each file is
  listed as "name - stored". There is no status, no result and no entry under
  **Recent batches**, and the batch page says "This batch was not found." Tell your operator
  and give them the Batch ID. A program that uses the API sees `"status": "stored"` for the
  batch and each file, and `"tracked": false`.

## Queued or Processing for a long time

- **Queued** (○)

  Your file is waiting behind other files. A recording can wait for hours behind other long
  recordings, and behind documents of the same or a higher priority. Recordings do not stop
  documents from being processed, as long as your operator runs the workers as delivered.
  If nothing moves for hours, processing may have stopped. Tell your operator. A file that has
  dropped out of the queue is not left like this: it is marked **Failed**, usually within
  minutes, and you can retry it.

- **Processing** (…)

  The file is being worked on. The service allows about 45 minutes for a document and two hours
  for a recording, then marks the file **Failed**. You do not need to keep the page open.

- **Partly failed** (!)

  Shown for a batch: at least one file failed and at least one completed. Open the batch and
  read each failed file.

## Failed files

Each failed file shows a reason and a line starting with "What to do:". The word in brackets
is the `error_code` in the batch ZIP's `metadata.json`.

- **"This type of file cannot be processed yet."** (`unsupported_file_type`)

  Word, Excel, PowerPoint, text, Markdown, CSV and GIF files always end like this. "What to do:
  Convert the file to PDF and upload it again." For a GIF you can also save it as PNG.
  There is no **Retry** button.

- **"The service that processes this kind of file is not set up."** (`pipeline_not_configured`)

  "What to do: Contact support. Your file is stored and can be processed once the service is set
  up." Tell your operator, then click **Retry** when they say it is ready.

- **"The processing service is not available right now."** (`service_unavailable`)

  "What to do: Try again in a few minutes." Click **Retry** later.

- **"The processing service failed on this file. The file may be damaged, or the service may
  have a problem."** (`service_error`)

  Shown for a recording when the transcription service answers with an internal error. It does
  that for audio it cannot read, and also for faults of its own. Check that the recording plays
  on your computer. If it does not, export it again, for example as WAV or MP3, and upload the
  new file. If it does, click **Retry** later, and tell your operator if it keeps failing.

- **"The file was read, but processing it failed."** (`processing_failed`)

  "What to do: Try again. If it keeps failing, the file may contain something that cannot be
  processed." Try **Retry** once, then try exporting the file again or tell your operator.

- **"The file could not be read. It may be damaged, too large or empty."** (`file_rejected`)

  "What to do: Check that the file opens on your computer, then upload it again."
  There is no **Retry** button.

  For a recording it can also mean that the transcription service measured it as longer than its
  limit (4 hours by default) or shorter than one second. The length is checked at upload, but
  cannot be read from every file. A WebM file saved straight from a browser recorder often states
  no length, which the service takes as too short. Save such a file as M4A or MP3 and upload that.

- **"The file is larger than the processing service accepts."** (`file_too_large`)

  "What to do: Split the file into smaller parts and upload them again, or ask your administrator
  to raise the service's size limit." There is no **Retry** button.

- **"Processing took too long and was stopped."** (`timeout`)

  "What to do: Try again, or split the file into smaller parts."

- **"Processing was interrupted before it finished."** (`worker_lost`)

  "What to do: Try again. Your file is still stored." Click **Retry**.

- **"Processing never started: the file dropped out of the queue."** (`not_started`)

  "What to do: Try again. Your file is still stored." Click **Retry**.

- **"The uploaded file is no longer stored."** (`file_missing`)

  "What to do: Upload the file again." There is no **Retry** button.

- **"Something went wrong while processing this file."** (`internal_error`)

  "What to do: Try again. If it keeps failing, contact support and give them the Batch ID and
  the file name." Both are on the batch page. See
  [What to send your operator](#what-to-send-your-operator).

- **"This file could not be processed."**

  The server gave no further reason. Tell your operator.

## Incomplete results

These appear on a **Completed** file and start with "Incomplete result:". The result is usable,
but something is missing from it. There is no **Retry** button on a completed file.

### Missing pages

The same file would be cut off in the same place. For a PDF, the "What to do:" line says: "Split
the document into smaller files and upload them again, or ask your administrator to raise the page
limit of the processing service."

- **"Only the first P of T pages were processed. The other M page(s) are not in the result."**
  or **"Only the first of T pages was processed. The other M page(s) are not in the result."**

  For a PDF, split it into parts of at most the number of pages processed, and upload them.
  "What to do:" may instead say: "Convert the file to PDF, or save each page as a separate image,
  and upload it again." That is for a TIFF with several pages.

- **"N page(s) at the end of the document were not processed."**

  Split the document and upload the parts.

- **"The processing service left out pages of the document, but did not say how many."**

  Split the document into smaller files and upload them again.

### Missing transcript files

The transcription service finished the recording but did not provide one or more of
`docling_dom.json`, `transcript.txt`, `transcript.srt` and `transcript.vtt`.

- **"The transcription service did not provide these transcript files: NAMES. The text of the
  transcript is in result.json."**

  Open `result.json` and take the text from `result`, `transcription`, `transcript`. If you need
  the text or subtitle files, upload the recording again. If they are still missing, tell your
  operator.

- **"The transcription service did not provide these transcript files: NAMES. result.json holds no
  transcript text either, which happens when the service hears no speech in a recording."**

  Play the recording. If it has no speech, for example it is silent or only music, there is
  nothing to transcribe, and uploading it again gives the same result. If it has speech, upload
  it again, and tell your operator if the files are still missing.

## Status panel and batch page

The status panel is below the upload box after an upload. Each batch also has a page, headed
**Batch status**.

- **"Loading status..."**

  Wait a moment.

- **"Updating live."** and **"Checking for updates regularly."**

  Both are normal. The second means the live connection is not in use. With several batches
  open, the panels take turns and each is updated less often.

- **"This batch was not found. It may have been removed, or it may belong to someone else."**

  Check that you are signed in with the email address you uploaded with, and that the address is
  complete. Batches are removed 7 days after their last change, unless your operator set
  another period.

- **"Could not get the latest status. Trying again shortly."**

  The page cannot get an answer from the server. What you see may be out of date. Check your
  connection, or wait and click **Try again**.

- **"Too many requests. Waiting before trying again."**

  The server is receiving too many requests from your address, which you may share with other
  people or tabs. The page waits as long as the server asks, usually a minute, and then carries
  on by itself. Close tabs you do not need.

- **"Some files are no longer stored here, so they are not listed. Upload them again if you
  still need their results."**

  The server has lost its records of some files in this batch. The batch then shows
  **Partly failed** or **Failed** and counts those files as failed. They are not in the batch
  ZIP, and their results cannot be downloaded from the web page. Upload them again, or ask
  your operator.

## Retry and download

- **There is no Retry button on a failed file**

  Trying again with the same file cannot work. Follow "What to do".

- **"This file is no longer marked as failed."**

  It was already retried, for example in another tab. Wait for the status to update.

- **"The processing queue is not available right now. Try again in a few minutes."**

  Click **Retry** later.

- **"The retry failed. Check your connection and try again."**

  The server did not answer. Check your connection and click **Retry** again.

- **"The server could not retry the file. Try again in a few minutes."**

  Click **Retry** later. Tell your operator if it continues.

- **"This file is no longer stored. Reload the page to see what is left."**

  The file or its batch has expired or was removed. Upload the file again.

- **"The server refused the retry. Reload the page and check who is signed in."**

  Check the email address at the top of the page. If it is yours, tell your operator.

- **"The retry failed. Reload the page and try again."**

  Tell your operator if it happens again.

- **"You are signed out. Reload the page to sign in again."** or
  **"Too many requests. Wait a minute, then try again."**

  Shown under a **Retry** or download button. Do what the message says.

- **There is no Download result or Download all (ZIP) button**

  The file has no result: it is still waiting, or it failed.

- **"There is nothing to download. The result may have been removed."**

  The result has expired or was deleted. Upload the file again.

- **"The download failed. Check your connection and try again."**

  The server did not answer in time. Click the button again. Very large downloads on a slow
  connection stop after five minutes.

- **"The server could not send the file. Try again in a few minutes."**

  Click the button later. Tell your operator if it continues.

- **"The server refused the download. Reload the page and check who is signed in."** or
  **"The download failed. Reload the page and try again."**

  Reload the page and check the email address at the top. Tell your operator if it continues.

## Recent batches

- **"Loading batches..."**

  Wait a moment.

- **"You have no batches yet. Upload files to start one."**

  Nothing was uploaded with this email address, or your batches have expired. Nothing appears
  here either when background processing is turned off.

- **"No batches with the status “STATUS”. Show all"**

  Click **Show all**.

- **"There are no batches on this page. Go to the first page"**

  Click **Go to the first page**.

- **"Could not load your batches. Check your connection and try again."** or
  **"Could not load your batches. Try again in a few minutes."**

  The first means there was no answer from the server, the second that the server could not
  send the list. Click **Try again**. If it continues, tell your operator.

## Backend API Status box

This box is at the bottom of the Upload page. It tells you whether the server answers and can
take uploads, and checks again every 30 seconds. **API Connected** does not mean that
processing works.

- **"Checking API connection..."**

  Wait a moment.

- **"Uploads Unavailable"** with **"The server cannot take uploads right now. Try again in a
  few minutes. If it goes on, tell your operator."**

  The server is running but cannot reach its database. Do not upload until the box shows
  **API Connected** again.

- **"API Offline"** with **"The server could not be reached. Check your connection."**

  Check your network or VPN. A development copy of the page adds a line about port 8000,
  which is for developers.

- **"API Offline"** with **"You are signed out. Reload the page to sign in again."**

  Reload the page.

- **"API Offline"** with **"The server is not available right now."** or
  **"The server did not return a health report"**

  Wait a few minutes. Tell your operator if it continues.

## Messages from the API

The web page does not show these, but you may see them if a script or another program calls the
API for you, or if you open an API address in the browser.

- **"Not authenticated"**, **"Missing authentication token"**, **"Token has expired"**,
  **"Invalid token audience"**, **"Invalid authentication token"** or
  **"Authentication failed"** (401): there is no valid sign-in. Sign in again. If it continues,
  tell your operator, because sign-in may be set up wrongly.
- **"Service tokens are not supported; sign in as a user"** (403): the API needs a person's
  sign-in, not a Cloudflare service token.
- **"File exceeds maximum size of 100MB"**: a reason in the list of refused files. Split the
  file. The web page does not send files over 90 MB.
- **"This Idempotency-Key was already used for a different upload."** (422): use a new key.
- **"The first request with this Idempotency-Key is still running."** (409): wait and repeat.
- **"Batch ID not found"** and **"Job ID not found"** (404), with the ID in place of `ID`: it
  does not exist, has expired, or belongs to someone else.
- **"This job has no result"** and **"This batch has no results"** (404): nothing to download.
- **"Only a failed job can be retried"** (409).
- **"Background processing is not available. Try again later."** (503): retry later.
- **"Rate limit exceeded: 60 requests per minute"** and
  **"Burst limit exceeded: 10 requests per second"** (429): wait for the time given in
  `Retry-After`. The numbers depend on the server's settings.
- **"Request blocked: potential SSRF attempt"** (400): a query parameter held an internal address.
- **"Internal server error"** (500): tell your operator the time and the `X-Correlation-ID`.

A 422 answer with a list of fields means that the request is not formed correctly, for
example an upload without files. The [API reference](../api-reference.md) is for developers.

## What to send your operator

1. **Batch ID**, in full. It is in the green box after an upload, and at the end of the batch
   page's address after `#/batch/`. If the upload failed, there is none.
2. **File name** of each affected file.
3. **Date, time and time zone** of the upload or of the error.
4. **The exact message**, copied or as a screenshot, and what you clicked just before.
5. **The email address** you were signed in with.

The web page does not show a correlation ID. These help too, if you can get them:

- **`trace_id`** of the file. Download the batch ZIP and open `metadata.json`. This works only
  if at least one file in the batch has a result.
- **`X-Correlation-ID`**, if your operator asks for it: open your browser's developer tools,
  go to the network view, repeat the action and look at the response headers of the failed
  request.

Do not send the file itself or screenshots of its contents unless your operator asks and you are
allowed to share it.
