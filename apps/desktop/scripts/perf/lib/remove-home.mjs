// Remove a throwaway HERMES_HOME, including the Python environments its backend built.

import { chmodSync, readdirSync, rmSync, statSync } from 'node:fs'
import { join } from 'node:path'

function subfolders(folder) {
  // A link's dirent is not a directory, so neither walk leaves the tree.
  return readdirSync(folder, { withFileTypes: true }).filter(entry => entry.isDirectory())
}

function unlockTree(folder) {
  chmodSync(folder, statSync(folder).mode | 0o200)
  for (const entry of subfolders(folder)) unlockTree(join(folder, entry.name))
}

// Hermes takes write permission off a finished environment's folders (pm.filesystem.lock_tree),
// and rmSync cannot empty a read-only folder. Same rule as pm.filesystem.unlock_environments.
function unlockEnvironments(folder) {
  const entries = readdirSync(folder, { withFileTypes: true })
  const environment = entries.some(entry => entry.name === '.lease-managed')
  for (const entry of entries.filter(entry => entry.isDirectory())) {
    if (!environment) unlockEnvironments(join(folder, entry.name))
    else if (entry.name === 'venv') unlockTree(join(folder, entry.name))
  }
}

export function removeHome(dir) {
  try {
    if (process.platform !== 'win32') unlockEnvironments(dir)
  } catch {
    // rmSync reports what cannot be removed.
  }
  // Retries EBUSY/EPERM while a just-killed process still holds the home's files.
  rmSync(dir, { recursive: true, force: true, maxRetries: 10, retryDelay: 200 })
}
