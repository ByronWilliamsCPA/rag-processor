---
title: "User Guide"
schema_type: common
status: published
owner: core-maintainer
purpose: "Show people who use the web page how to upload files and get their results."
tags:
  - guide
  - usage
---

This guide is for people who upload files through the RAG Processor web page. If something
goes wrong, look up what you see in [Troubleshooting](troubleshooting.md).

## Before you start

The service takes your files, sends each one to a processing service and keeps what comes
back for you to download. Know these limits first:

- **Only some file types are processed.** PDF, PNG, JPEG, TIFF and WebP files, and audio and
  video files. Word, Excel, PowerPoint, text, Markdown, CSV and GIF files can be uploaded, but
  they always fail with "This type of file cannot be processed yet."
- **A PDF or image result does not contain the text of your document.** It is a report about
  the file. See [What is in a result](#what-is-in-a-result).
- **You cannot read results on the web page.** You download them as files.
- **You cannot delete an upload** or cancel one that the server has accepted.
- **Only you can see your batches.** There is no sharing on the web page.

## Quick start

1. Open the web address you were given and sign in.
2. On the **Upload** page, drag files onto the box, or click the box to choose them.
3. Click **Upload Files**.
4. Watch the status of your files appear below the upload box, under a heading such as
   **Batch 1a2b3c4d**.
5. When a file shows **Completed**, click **Download result**.

Processing time depends on the size of the files and on how many other files are waiting.

## Sign in

Access is controlled by Cloudflare Access. When you open the web address, you are asked to sign
in on a Cloudflare page. How you prove who you are (for example a company account or a code by
email) depends on how your organisation set it up. Ask the person who gave you the address if
you cannot get in.

Once you are in, your email address and a **Logout** button are at the top of the page. Your
batches belong to that email address, so sign in with the same one to find them again.

The **Backend API Status** box at the bottom of the Upload page shows **API Connected**,
**Uploads Unavailable** or **API Offline**. "API Connected" means the server answered and can
take uploads. It does not mean that processing is working. "Uploads Unavailable" means an
upload would be refused at the moment, so wait before you send files.

## Choose files

### Accepted types

| Kind | File types | Processed? |
| --- | --- | --- |
| PDF | `.pdf` | Yes |
| Images | `.png`, `.jpg`, `.jpeg`, `.tif`, `.tiff`, `.webp` | Yes. Only the first page of a multi-page TIFF |
| GIF | `.gif` | No |
| Audio | `.mp3`, `.wav`, `.m4a`, `.ogg`, `.flac` | Yes, sent for transcription |
| Video | `.mp4`, `.webm`, `.mov` | Yes, sent for transcription |
| Office | `.doc`, `.docx`, `.xls`, `.xlsx`, `.ppt`, `.pptx` | No |
| Text | `.txt`, `.md`, `.markdown`, `.csv` | No |

Other types, including BMP and ZIP, are refused.

The server reads what is inside a file, so renaming a file to another ending does not change
what it is.

The processing service has its own rules for audio and video, so a type in the table can still
fail there. For example, a recording can be too short or unreadable.

### Size and page limits

These are the limits with the standard settings. Here 1 MB is 1,048,576 bytes.

| Limit | Value |
| --- | --- |
| Any file, through the web page | 90 MB |
| PDF and image files (PDF, PNG, JPEG, TIFF, WebP) | 50 MB |
| Length of a recording, audio or video | 4 hours |
| Pages of a PDF that are processed | The first 100 |
| Pages of a TIFF that are processed | The first 1 |
| Files sent in one request | 100 |

- The hint under the upload box shows the size limits in force, for example
  "Max 90MB per file (PDF and image files: 50MB)". Trust the hint if it differs from this page.
- The page limits belong to the processing service. Your operator can change them.
- The length of a recording is checked when you upload it, not when you choose it. A longer one
  is listed under **Files not accepted**. Cut it into parts. Saving it in a smaller format does
  not help. Your operator can change the limit.
- You can choose more than 100 files, or more than 90 MB in total. The page sends them in
  several requests, and each request becomes a batch of its own.
- Your operator can set lower limits for one request. The page then follows them.

### Files that are refused

The page refuses some files as soon as you choose them: an unsupported ending, more than
90 MB, or a PDF or image over 50 MB. The sizes are lower if your operator set lower limits.
The reason appears in a red box.

The server checks the rest when you upload. It refuses, for example, empty files, PDFs that
need a password, damaged PDFs and recordings over the length limit. Accepted files are still
uploaded, and the others are listed
under **Files not accepted** with the reason. If the server refuses every file, nothing is
uploaded, and the reasons appear in a red box.

## Upload

1. Check the list under **Selected Files**. The **×** button removes one file and
   **Clear All** removes all of them.
2. Choose a **Priority**: **High**, **Normal** (the usual choice) or **Low**. Waiting files with
   a higher priority are processed first. Priority does not speed up the upload, and it does not
   stop a file that is already being processed. Among files of the same priority, documents are
   taken before recordings.
3. Click **Upload Files**. A percentage shows how much has been sent. Keep the page open until
   the upload ends.

When it works, a green box shows a message such as "Successfully uploaded 3 file(s)" and the
**Batch ID**. A batch is the group of files you sent together.

**Write down the Batch ID, or bookmark the batch page.** To open the batch page, click
**Recent batches** and then the batch. Your operator will ask for the Batch ID if you report a
problem. The green box and the status below it are gone if you reload the page.

If the server cannot be reached part of the way, the files stay selected. Click **Retry**
without changing the files or the priority, so that the server can recognise the repeat. It does so
only while background processing is on, and for 24 hours.

If the green box says "The files were stored, but background processing is turned off on this
server. They will not be processed now.", there will be no status and no results, and the batch
does not appear under **Recent batches**. Contact your operator.

## Follow the status

After an upload, a status panel appears below the upload box. Its heading is **Batch** and the
first eight characters of the Batch ID. Each batch also has a page of its own, headed
**Batch status**. Both show the Batch ID in full. While files are waiting or being
processed, both update by themselves and say "Updating live." or "Checking for updates
regularly." With several batches open, each is updated less often, so that the page stays
within the server's request limit.

### Time left

While a batch is unfinished, the panel may say how long it still needs, for example "About 3 to
5 minutes left, judging by similar files processed recently." It is a range, not a promise. It is
worked out from:

- for audio and video, how long the recording plays, and how long recordings of the same type took
  lately for their length, however large or small the files are;
- for other files, how long recent files of the same type and similar size took;
- what is waiting in the queue before your files;
- how many workers are there to take them.

It assumes that nothing further is uploaded. A file of high priority that someone uploads after
yours can push your time back.

It can also be plainly wrong. A document that takes much longer than others of its size did, for
example, cannot be foreseen. Nor is the time to send a very large recording to the transcription
service counted apart from its length. The estimate is too short until that file has run over its
usual time, and then it disappears.

Often there is no estimate at all. That is deliberate: none is shown rather than a doubtful one.
For example:

- fewer than five files like one of those waiting (yours or ahead of yours) were processed in the
  last week;
- files like it took very different times;
- the length of a recording waiting could not be read from the file (for example a WebM saved
  straight from a browser recorder, or an MP3 whose bit rate varies and that does not say how long
  it is), or the recording was uploaded before lengths were kept;
- a recording is much longer or much shorter than any transcribed lately;
- a file is taking longer than usual, or the processing service just failed;
- the worker that had one of your files stopped, or no worker is running to take the rest;
- very many files are waiting ahead of yours.

No estimate does not mean that something is wrong.

### File status

| Status | Symbol | Meaning | What to do |
| --- | --- | --- | --- |
| **Queued** | ○ | Waiting for its turn | Wait |
| **Processing** | … | Being processed now | Wait |
| **Completed** | ✓ | Finished | Download the result, and read any warning |
| **Failed** | ✕ | No result | Read the reason and "What to do" below it |

A batch can also be **Partly failed** (!): some files completed and others failed.

Under the batch name, a line such as "3 of 5 finished, 1 failed, 1 incomplete" counts the
files. Finished includes failed files. Incomplete counts files that have a warning.

Under each file name you also see how it is handled: **Document processing**,
**Text recognition (OCR)** or **Transcription**. This is the route the file was given. It does
not mean that the result contains recognised text.

A long wait in **Queued** can be normal. The files ahead of yours are processed first, and the
service allows about 45 minutes for one document and two hours for one recording before it
gives up. Long recordings do not stop documents from being processed, but a recording can wait
for hours behind other recordings. If nothing changes for much longer than that, tell your operator.

### Warnings

A file can be **Completed** and still be missing something. It then shows **Incomplete result:**
with what is missing and what to do:

- **Pages of a document.** The message gives the number of pages left out, when known. For a PDF,
  split the document into parts no longer than the number of pages that were processed, and upload
  those. For a TIFF, convert it to PDF or save each page as its own image.
- **Transcript files of a recording.** The message names the files that the transcription service
  did not provide, and says whether `result.json` still holds the text. If it does, take the text
  from there, or upload the recording again. A recording in which the service hears no speech
  also gets this message; uploading that one again does not help.

Always check for this message before you rely on a result.

## Get your results

### One file

Click **Download result** next to a completed file.

| You uploaded | You get |
| --- | --- |
| `report.pdf` or an image | `report-result.json` |
| `meeting.wav` or another recording | `meeting-results.zip` |

If the transcription service gave back only `result.json`, a recording downloads as
`meeting-result.json` instead, and the file is marked **Incomplete result:**.

### A whole batch

Click **Download all (ZIP)** at the top of the batch. The button is there once at least one file
has a result. The file is named like `batch-1a2b3c4d-results.zip` and contains:

- one folder for each file that has a result, such as `001-report` or `003-meeting` (the number
  is the file's position in the batch, so numbers can be missing);
- `metadata.json`, which lists **every** file in the batch with its status, error code,
  warnings, times and `trace_id` (a reference number for your operator).

Failed and unfinished files have no folder. Download the ZIP again after they succeed.

### What is in a result

**PDF and image files** give `result.json`. It is written by the document processing service and
describes the file: for example the number of pages, the type of PDF, quality scores, the number
of problems found on each page, and a recommendation for how to read the text. It does **not**
contain the text of the document, and you do not get a cleaned copy of the file. The exact
fields are set by that service and can change. If pages were left out, the file also has a
`gateway_warnings` entry.

**Audio and video files** give a ZIP with `result.json` and, when the transcription service
provides them, the files below. If some are missing, the page says that the result is incomplete.

| File | Contents |
| --- | --- |
| `transcript.txt` | The transcript as plain text |
| `transcript.srt`, `transcript.vtt` | Subtitles with times |
| `docling_dom.json` | The transcript as structured data, for other programs |

If any of these four files is missing, the recording shows **Incomplete result:**, `metadata.json`
lists the warning, and `result.json` has a `gateway_warnings` entry that names the missing files.

Transcription expects English unless your operator has set another language. You cannot choose
the language on the web page. Check transcripts before you rely on them.

## Find earlier uploads

Click **Recent batches**. Batches are listed with a short ID, the number of files, how long ago
they were uploaded and their status. File names are only shown after you open a batch.

- Use **Status:** to show only **Queued**, **Processing**, **Completed**, **Partly failed** or
  **Failed** batches.
- The list does not update by itself. Click **Refresh**.
- **Previous** and **Next** move through pages of 20 batches.

The address of a batch page can be bookmarked. It only opens for the person who uploaded it.

## Retry a failed file

A **Retry** button appears under a failed file when trying again could help. It processes the
stored copy again, so you do not have to upload it again. Earlier errors are kept under
**Earlier attempts**.

If there is no **Retry** button, trying again with the same file cannot work. Follow the
"What to do" text: for example convert the file, split it, or upload it again.

A retry changes the batch, so the time the whole batch is kept starts again, for all of its
files.

## How long files are kept

| What | How long, with the standard settings |
| --- | --- |
| Batch history, statuses and downloads on the web page | 7 days after the last change |
| Your uploaded files and results on the server | No time limit: they are not deleted |

After the 7 days, the batch leaves **Recent batches** and you can no longer download its
results from the web page. **Download what you need before then.** Your files may still be on
the server even though you cannot see them.

Your operator can change both periods, so ask them what applies to you. Ask them too if a file
has to be deleted, because the web page cannot do it.
