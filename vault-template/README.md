# hexera-brain

The team's shared knowledge: plain markdown, edited in Obsidian, kept in Git.
Archivum indexes it so everyone's agents can find it.

| Folder | One page per |
| --- | --- |
| `projects/` | project, named by its slug (`projects/billing.md`) |
| `decisions/` | decision, with why and what was ruled out |
| `problems/` | problem worth remembering, with its error text and fix |
| `patterns/` | reusable approach, with when *not* to reuse it |
| `people/` | person: role and what to ask them about |

## Writing pages

- In Obsidian, open this folder as a vault, turn on the **Templates** core plugin and
  insert a template from `_templates/`.
- Put one idea under each heading. Agents get sections, not whole pages.
- Link with `[[patterns/queue-retry]]`. Agents see which pages a section links to.
- `project: billing` in a page's properties says which project it is about.
- Commit and push. Pages reach Archivum when someone runs the sync.

## What to keep out

- **Everything committed here is visible to the whole team, and Git keeps it even after you
  delete it.** No property such as `private: true` changes that. Keep personal notes in another vault.
- No passwords, tokens or customer data.
- Do not edit `_generated/`. Archivum writes it, and it is never read back.
