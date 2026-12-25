import '@testing-library/jest-dom/vitest'
import { beforeEach } from 'vitest'
import { resetPacing } from '@/lib/pacing'

// The pace is that of the page, so each test starts with a page of its own
beforeEach(resetPacing)
