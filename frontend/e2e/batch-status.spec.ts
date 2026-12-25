/**
 * E2E tests for batch status, results and history.
 *
 * The backend is replaced by e2e/mockBackend.ts, so these run without a server.
 */

import { open, readFile } from 'node:fs/promises'
import { test, expect, type Page } from '@playwright/test'
import { MockBackend, minutesAgo, mockJob, type MockBatch } from './mockBackend'

const BATCH_ID = '3f2a1b9c-0d4e-4f5a-8b6c-7d8e9f0a1b2c'

const TIMEOUT = {
  status: 'failed',
  error_code: 'timeout',
  error_message: 'Processing took longer than 10 minutes and was stopped.',
  suggested_action: 'Split the recording into shorter parts and upload them again.',
} as const

function currentBatch(): MockBatch {
  return {
    batch_id: BATCH_ID,
    created_at: minutesAgo(3),
    jobs: [
      mockJob('annual-report.pdf', { status: 'completed', has_result: true }),
      mockJob('interview.wav', { status: 'processing', pipeline: 'transcription' }),
      mockJob('contract-scan.pdf', { pipeline: 'ocr' }),
    ],
  }
}

function finishedBatches(count: number): MockBatch[] {
  return Array.from({ length: count }, (_, index) => ({
    batch_id: `${String(index).padStart(8, '0')}-aaaa`,
    created_at: minutesAgo(10 + index * 45),
    jobs: [mockJob('a.pdf', index % 5 === 0 ? TIMEOUT : { status: 'completed' })],
  }))
}

/** Check everything below the header, which is not part of these pages. */
async function expectContentFits(page: Page) {
  const sticksOut = await page.evaluate(() =>
    [...document.querySelectorAll('.main-nav, .main-nav *, main, main *')]
      .filter((element) => element.getBoundingClientRect().right > window.innerWidth)
      .map((element) => `${element.tagName}.${element.className}`)
  )
  expect(sticksOut).toEqual([])
}

function fileRow(page: Page, filename: string) {
  return page.getByRole('list', { name: 'Files in this batch' }).getByRole('listitem').filter({
    hasText: filename,
  })
}

test.describe('Batch status', () => {
  test('should follow an upload until it is finished', async ({ page }) => {
    const backend = await MockBackend.install(page)
    backend.batches = [
      { batch_id: BATCH_ID, created_at: minutesAgo(0), jobs: [mockJob('a.pdf'), mockJob('b.wav')] },
    ]
    backend.ingestResponse = {
      batch_id: BATCH_ID,
      status: 'queued',
      total_files: 2,
      jobs: backend.batches[0].jobs,
      message: 'Successfully uploaded 2 file(s)',
      tracked: true,
      rejected: [{ filename: 'empty.pdf', reason: 'The file is empty.' }],
    }
    await page.goto('/')

    await page.locator('input[type="file"]').setInputFiles([
      { name: 'a.pdf', mimeType: 'application/pdf', buffer: Buffer.from('a') },
      { name: 'b.wav', mimeType: 'audio/wave', buffer: Buffer.from('b') },
      { name: 'empty.pdf', mimeType: 'application/pdf', buffer: Buffer.from('') },
    ])
    await page.getByRole('button', { name: 'Upload Files' }).click()

    await expect(page.getByText('Successfully uploaded 2 file(s)')).toBeVisible()
    await expect(page.getByText('empty.pdf: The file is empty.')).toBeVisible()
    await expect(page.getByText('0 of 2 finished')).toBeVisible()
    await expect(page.getByText('Updating live.')).toBeVisible()

    backend.update('a.pdf', { status: 'completed', has_result: true })
    await expect(page.getByText('1 of 2 finished')).toBeVisible()
    await expect(fileRow(page, 'a.pdf')).toContainText('Completed')

    backend.update('b.wav', TIMEOUT)
    await expect(page.getByText('2 of 2 finished, 1 failed')).toBeVisible()
    await expect(page.getByText('Partly failed')).toBeVisible()
    await expect(fileRow(page, 'b.wav')).toContainText(TIMEOUT.error_message)
    await expect(fileRow(page, 'b.wav')).toContainText(TIMEOUT.suggested_action)
    await expect(page.getByText('Updating live.')).toBeHidden()
  })

  test('should send a large selection in parts and repeat the one that failed', async ({
    page,
  }, testInfo) => {
    const MB = 1024 * 1024
    const names = ['keynote.mp4', 'panel.mp4', 'too-large.mp4']
    const paths = names.map((name) => testInfo.outputPath(name))
    for (const [index, size] of [60 * MB, 70 * MB, 91 * MB].entries()) {
      // Only sets the length, so the file takes no space on the disk
      const file = await open(paths[index], 'w')
      await file.truncate(size)
      await file.close()
    }

    const backend = await MockBackend.install(page)
    backend.batches = names.slice(0, 2).map((name, index) => ({
      batch_id: `${index + 1}${BATCH_ID.slice(1)}`,
      created_at: minutesAgo(0),
      jobs: [mockJob(name, { pipeline: 'transcription' })],
    }))
    const [keynote, panel] = backend.batches.map((batch) => ({
      json: {
        batch_id: batch.batch_id,
        status: 'queued',
        total_files: 1,
        jobs: batch.jobs,
        message: 'Successfully uploaded 1 file(s)',
        tracked: true,
        rejected: [],
      },
    }))
    const queueIsDown = { status: 503, json: { detail: 'The queue is not available.' } }
    backend.ingestReplies = [keynote, queueIsDown, panel]
    await page.goto('/')

    await page.locator('input[type="file"]').setInputFiles(paths)
    await expect(page.getByText('Selected Files (2)')).toBeVisible()
    await expect(page.getByRole('alert')).toHaveText(
      /too-large\.mp4: this file is 91 MB\. Files over 90 MB cannot be uploaded\./
    )
    await page.getByRole('button', { name: 'Dismiss error' }).click()

    await page.getByRole('button', { name: 'Upload Files' }).click()
    await expect(page.getByRole('alert')).toContainText(
      'Not uploaded: panel.mp4. The queue is not available.'
    )
    await expect(fileRow(page, 'keynote.mp4')).toBeVisible()
    await expectContentFits(page)

    await page.getByRole('button', { name: 'Retry upload' }).click()
    await expect(page.getByText('The files were sent in 2 parts')).toBeVisible()
    await expect(page.getByRole('alert')).toBeHidden()
    await expect(fileRow(page, 'keynote.mp4')).toBeVisible()
    await expect(fileRow(page, 'panel.mp4')).toBeVisible()
    await expectContentFits(page)

    const [first, second, retry] = backend.uploads
    expect(backend.uploads).toHaveLength(3)
    expect(first.idempotencyKey).toMatch(/^[0-9a-f-]{36}$/)
    expect(second.idempotencyKey).not.toBe(first.idempotencyKey)
    expect(retry.idempotencyKey).toBe(second.idempotencyKey)
  })

  test('should follow the batch again after a retry', async ({ page }) => {
    const backend = await MockBackend.install(page)
    backend.batches = [
      { batch_id: BATCH_ID, created_at: minutesAgo(9), jobs: [mockJob('b.wav', TIMEOUT)] },
    ]
    await page.goto(`/#/batch/${BATCH_ID}`)

    await page.getByRole('button', { name: 'Retry b.wav' }).click()
    await expect(fileRow(page, 'b.wav')).toContainText('Queued')
    await expect(fileRow(page, 'b.wav')).toBeFocused()
    await expect(page.getByText('Updating live.')).toBeVisible()

    backend.update('b.wav', { status: 'completed', has_result: true })
    await expect(page.getByText('1 of 1 finished')).toBeVisible()
  })

  test('should download one result and all results', async ({ page }) => {
    const backend = await MockBackend.install(page)
    backend.batches = [currentBatch()]
    await page.goto(`/#/batch/${BATCH_ID}`)

    const one = page.waitForEvent('download')
    await page.getByRole('button', { name: 'Download result for annual-report.pdf' }).click()
    const result = await one
    expect(result.suggestedFilename()).toBe('annual-report.pdf.md')
    expect(await readFile(await result.path(), 'utf8')).toBe('# annual-report.pdf')

    const all = page.waitForEvent('download')
    await page.getByRole('button', { name: 'Download all (ZIP)' }).click()
    expect((await all).suggestedFilename()).toBe('batch-3f2a1b9c-results.zip')
  })

  test('should keep updating without a live connection', async ({ page }) => {
    await page.clock.install()
    const backend = await MockBackend.install(page)
    backend.refuseSocketsWith = 4401
    backend.batches = [currentBatch()]
    await page.goto(`/#/batch/${BATCH_ID}`)
    await expect(page.getByText('Checking for updates every 5 seconds.')).toBeVisible()

    backend.update('interview.wav', { status: 'completed' })
    await page.clock.runFor(5000)
    await expect(page.getByText('2 of 3 finished')).toBeVisible()
  })

  test('should say when files are stored but not processed', async ({ page }) => {
    const backend = await MockBackend.install(page)
    backend.ingestResponse = {
      batch_id: BATCH_ID,
      status: 'queued',
      total_files: 1,
      jobs: [mockJob('a.pdf')],
      message: 'Successfully uploaded 1 file(s)',
      tracked: false,
      rejected: [],
    }
    await page.goto('/')
    await page
      .locator('input[type="file"]')
      .setInputFiles({ name: 'a.pdf', mimeType: 'application/pdf', buffer: Buffer.from('a') })
    await page.getByRole('button', { name: 'Upload Files' }).click()

    await expect(page.getByText(/background processing is turned off/)).toBeVisible()
    expect(backend.requests).toEqual([])
  })

  test('should explain a link to an unknown batch', async ({ page }) => {
    await MockBackend.install(page)
    await page.goto('/#/batch/no-such-batch')
    await expect(page.getByRole('alert')).toContainText('This batch was not found')
  })
})

test.describe('Recent batches', () => {
  test('should open a batch and return to the same filter', async ({ page }) => {
    const backend = await MockBackend.install(page)
    backend.batches = [currentBatch(), ...finishedBatches(24)]
    await page.goto('/')
    await page.getByRole('link', { name: 'Recent batches' }).click()

    await expect(page).toHaveTitle('Recent batches | RAG Processor')
    await expect(page.getByText('Showing 1 to 20 of 25')).toBeVisible()
    await expect(page.getByRole('link', { name: /Batch 3f2a1b9c/ })).toContainText('3 minutes ago')

    await page.getByRole('button', { name: 'Next' }).click()
    await expect(page.getByText('Showing 21 to 25 of 25')).toBeVisible()

    await page.getByLabel('Status:').selectOption('Processing')
    await expect(page.getByText('Showing 1 to 1 of 1')).toBeVisible()
    await page.getByRole('link', { name: /Batch 3f2a1b9c/ }).click()
    await expect(page.getByText('1 of 3 finished')).toBeVisible()

    await page.goBack()
    await expect(page.getByText('Showing 1 to 1 of 1')).toBeVisible()
    await expect(page.getByLabel('Status:')).toHaveValue('processing')
  })

  test('should invite to upload when there are no batches', async ({ page }) => {
    await MockBackend.install(page)
    await page.goto('/#/history')
    await expect(page.getByText('You have no batches yet.')).toBeVisible()
    await page.getByRole('link', { name: 'Upload files' }).click()
    await expect(page.getByRole('heading', { name: 'Upload Files' })).toBeVisible()
  })

  test('should work with the keyboard only', async ({ page }) => {
    const backend = await MockBackend.install(page)
    backend.batches = [currentBatch()]
    await page.goto('/#/history')
    const batchLink = page.getByRole('link', { name: /Batch 3f2a1b9c/ })
    await expect(batchLink).toBeVisible()

    await page.getByRole('button', { name: 'Refresh' }).focus()
    await page.keyboard.press('Tab')
    await expect(batchLink).toBeFocused()
    await expect(batchLink).toHaveCSS('outline-style', 'solid')

    await page.keyboard.press('Enter')
    await expect(page.getByRole('main')).toBeFocused()
    const downloadAll = page.getByRole('button', { name: 'Download all (ZIP)' })
    await expect(downloadAll).toBeVisible() // Tab skips what has not loaded yet
    await page.keyboard.press('Tab')
    await expect(downloadAll).toBeFocused()
  })
})

test.describe('On a phone', () => {
  test.use({ viewport: { width: 375, height: 740 } })

  test('should fit the screen', async ({ page }) => {
    const backend = await MockBackend.install(page)
    const batch = currentBatch()
    batch.jobs.push(
      mockJob(
        'a_very_long_file_name_without_any_spaces_from_the_document_scanner_0001.pdf',
        TIMEOUT
      )
    )
    backend.batches = [batch, ...finishedBatches(24)]

    await page.goto(`/#/batch/${BATCH_ID}`)
    await expect(page.getByText('2 of 4 finished, 1 failed')).toBeVisible()
    await expectContentFits(page)

    await page.getByRole('link', { name: 'Show all recent batches' }).click()
    await expect(page.getByText('Showing 1 to 20 of 25')).toBeVisible()
    await expectContentFits(page)
  })
})
