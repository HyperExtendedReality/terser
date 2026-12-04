// Reads one JSON feed from stdin and validates it with the HUD's pure validator (exit 0 = valid).
import { validateFeed } from './pure.ts'
let input = ''
for await (const chunk of process.stdin) input += chunk
const feed = JSON.parse(input.trim().split(/\r?\n/).pop())
process.exit(validateFeed(feed) ? 0 : 3)
