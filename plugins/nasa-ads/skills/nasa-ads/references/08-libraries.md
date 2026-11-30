# SciX Libraries

Contents: [Safety boundaries](#safety-boundaries) · [Operations](#operations) · [Results](#results)

Remote SciX libraries live in the user's SciX account and are managed with direct HTTP; the personal SQLite library uses [06-literature-memory.md](06-literature-memory.md). Build every request with the [safety rules](09-http-fallback.md#safety), [credential preflight](09-http-fallback.md#credential-preflight), client templates, and [response handling](09-http-fallback.md#response-handling) in the HTTP fallback reference. If `ADS_API_TOKEN` is absent, stop with the token-settings link from [troubleshooting](../SKILL.md#troubleshooting).

## Safety Boundaries

Keep read-only calls as the default. Verify explicit authorization for:

- deleting or emptying a library;
- bulk removal or query-based removal;
- granting, revoking, or changing another user’s permissions;
- replacing or deleting a document note;
- transferring library ownership.

An explicit user request for an exact action and scope supplies authorization, and it stays valid in later turns for that same action and scope. Prepare the exact target and effects before asking for any missing authorization.

Use the library ID returned by SciX. A library name is not an endpoint identifier.

## Operations

| Task | Method and path | Body or notes |
|---|---|---|
| List libraries | `GET /biblib/libraries` | Optional `start`, `rows`, `sort`, `order`, `access_type` |
| View a library | `GET /biblib/libraries/<id>` | Optional `start`, `rows`, `sort`, `fl`, `raw`, `notes` |
| Create a library | `POST /biblib/libraries` | `name`, `description`, `public`, `bibcode` |
| Add or remove papers | `POST /biblib/documents/<id>` | `bibcode` plus `action` |
| Update metadata | `PUT /biblib/documents/<id>` | Include only changed fields |
| Delete a library | `DELETE /biblib/documents/<id>` | Verify explicit authorization |
| Add or remove by query | `POST /biblib/query/<id>` | `params` plus `action` |
| Set operations | `POST /biblib/libraries/operations/<id>` | See the rules below |
| View permissions | `GET /biblib/permissions/<id>` | Read-only |
| Change permissions | `POST /biblib/permissions/<id>` | `email` plus changed permission flags |
| Read a note | `GET /biblib/notes/<id>/<bibcode>` | Read-only |
| Add or replace a note | `POST` or `PUT /biblib/notes/<id>/<bibcode>` | `content`; verify authorization for replacement |
| Delete a note | `DELETE /biblib/notes/<id>/<bibcode>` | Verify explicit authorization |
| Transfer ownership | `POST /biblib/transfer/<id>` | `email`; verify explicit authorization |

For `access_type`, use only the documented values `all`, `owner`, or `collaborator`.

Create:

```json
{
  "name": "Reading List",
  "description": "Optional description",
  "public": false,
  "bibcode": ["2016PhRvL.116f1102A"]
}
```

Add or remove papers:

```json
{
  "bibcode": ["2016PhRvL.116f1102A"],
  "action": "add"
}
```

Use `"action": "remove"` only after checking explicit authorization when the removal is bulk.

Add or remove by query:

```json
{
  "params": {
    "q": "black holes",
    "fq": "database:astronomy"
  },
  "action": "add"
}
```

Include documented `start`, `rows`, or `sort` inside `params` when requested.

Change permissions:

```json
{
  "email": "user@example.com",
  "permission": {
    "read": true,
    "write": true
  }
}
```

Include only permission flags the user requested.

Add or replace a document note:

```json
{
  "content": "Why this paper belongs in the library"
}
```

Transfer ownership:

```json
{
  "email": "new-owner@example.com"
}
```

Set operations:

```json
{
  "action": "union",
  "libraries": ["secondary-library-id"],
  "name": "Combined Library"
}
```

- `union`, `intersection`, and `difference` create a result library; include a unique `name` when the user supplied one.
- `copy` sets `libraries` to one destination library ID. SciX appends the primary library’s contents without emptying the destination.
- `empty` omits `libraries` and requires explicit authorization.

## Results

For reads, present library metadata and requested documents or permissions. For mutations, identify the exact operation SciX accepted and any returned library ID. Never imply success from the request alone; verify the response.
