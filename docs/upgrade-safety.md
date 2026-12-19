# Recovering from a broken Kalinka release

Design proposal and test results for `kalinka-v5.26.1` at `d8811eaf`, 19 December 2026.
The experiments describe that release. The current installer implements the first two repair phases.
See the [Reinstall implementation plan](reinstall-plan.md) for the order of changes and acceptance tests.
[Debian maintenance](supervisor-system-updates.md) is a separate Supervisor operation.

**Once a release may have written incompatible data, repair forward.** Ship a higher
patch that removes the faulty behaviour and retains the readers and migrations for
everything already written. Let users keep playing during a model rebuild by
temporarily reducing search features. This needs one set of track vectors.

## What to do about a broken release today

1. Stop distributing the bad combination and pause automatic upgrades where possible.
   Record the exact packages, wheels, enabled plugins, runtime, logs and last successful
   start. Keep existing data, keys and any pre-upgrade backup. Avoid a library rebuild.
2. Reproduce on a copy. Test the corrective release from the last good version,
   from the broken one after first start, and from each possible interruption point.
   Include devices that skipped the broken version. Preserve user edits made since
   the upgrade. If data was already destroyed, a fix can prevent further loss but
   recovery may still need an earlier backup.
3. Publish the fix under a higher version and verify both discovery paths.
   [Core](../packages/kalinka-server/src/kalinka_server/update_check.py) reads the release feed and the
   [installer](../scripts/install-release.sh) selects stable releases via the API.
   Changing a Latest badge alone is insufficient. Verify the assets actually served.
4. Where Core cannot start, [Supervisor Reinstall](supervisor-control.md) can fetch
   the published installer once the fix is its stable target. It needs working
   networking, APT and system Python. The 5.26.1 installer could also update
   Supervisor. The revised repair path leaves it in place. The button has no
   specific repair-version selector. If no compatible fix is available,
   preserve the installation and report that repair is pending.
5. Check the installed versions, active sources and user data below. Resume updates
   only after actual use succeeds. If a full restore is necessary, preserve the
   broken state first, describe which later edits will be lost and get consent.
   Use a compatible version and matching recovery key as described in
   [Back up and restore](backup.md).

### Why version numbers and startup checks are insufficient

In a Debian 13 amd64 test with published packages, 5.26.1 → 5.26.0 worked for the
sample configuration. With **5.26.0 → 5.25.1**, all eight package and Python
versions matched their targets and Local Files reported ready. The old reader
ignored the new [encrypted settings](../packages/kalinka-server/src/kalinka_server/config_overrides.py). It used the
default music folder, re-enabled Jamendo and reduced the index from one track
to zero. The WAV remained on disk. No SQL schema change was needed to cause this.

A separate offline systemd test restored the matching 5.25.1 settings, state,
environment and packages after a 5.26.1 upgrade. Identity, configured library
and track survived another restart. This demonstrates recovery from a matched
snapshot for that fixture. It says nothing about preserving later edits.

## Proposed release and recovery contract

| Last durable state | What Supervisor should offer |
| --- | --- |
| Download, validation or staging failed | Discard staged files. Keep running the current set. |
| Package replacement interrupted, no incompatible writer has run | Start no affected service. Reconcile dpkg and runtime from the journal. Complete the verified target or restore the exact prior set if its data contract still holds. |
| A migration or new writer may have started, including a package script | Resume the idempotent step with the same verified build if safe, or install a designated compatible repair. Refuse older writers by default. |
| New software launched and users made changes | Keep the new data. Offer the compatible repair even if the dashboard or Core is broken. A previous binary is eligible only with proven read **and write** compatibility for all live stores and protocols. |
| Only a derived feature failed | Show the affected feature and progress. Keep playback and unaffected features available. Retry that feature independently. |
| Corrupt user data, unknown future format or missing key | Keep original files untouched. Stop writes to the affected store, disable destructive cleanup and explain repair or backup options. Never silently initialize defaults. |

### Select one complete release

Publish a signed, immutable manifest after all assets and upgrade tests pass.
Stage privately before promotion. Include digests, platform, supported starting
formats, minimum readers and writers, migration steps, required disk space,
compatible peers, superseded builds and known repair targets. Resolve one
approved plan per player and retain it across restarts. Reject partial assets,
unresolved dependencies, unexpected removals, held targets and untested jumps.
Use a tested intermediate release when a direct migration is unsupported.
All automatic, manual, renderer and reinstall entry points must respect withdrawn
versions, including cached offers. Allow explicit repair when Core is down.
A withdrawn build must never become the fallback on a retry.

For example, suppose release B changes the settings format and later fails
in the renderer handshake. Release C can restore A's handshake behaviour while
keeping B's settings reader, writer and migration. Test A → C, B → C, and an
interrupted A → B followed by C. Include a setting edited under B. If an
offline player already crossed that boundary, keeping A's packages alone will
not repair it. It needs a compatible local build or access to C.

| Install group | Validate before stopping the player |
| --- | --- |
| [Server and bundled plugins](../RELEASING.md) | One application tag for the server and every applicable installed plugin. Account for all six bundled plugins, absent or disabled ones and any deliberate additions. Pin the separately numbered SDK by artifact, even when its version repeats. |
| Optional and third-party plugins, local wheels | Check SDK, Core, Python and native dependencies together. Include plugin data migrations. Quarantine pending install requests and stale wheels. Refuse an incompatible enabled plugin or offer explicit isolation with settings preserved. |
| [Python bootstrap](../packages/kalinka-server/scripts/bootstrap.sh) | Stage the complete verified dependency set. Test a clean environment at its final path with downloads disabled. Verify imports, wheel versions and `pip check`. Today the highest wheel can win and individual installs can be skipped. |
| Web UI, optional kiosk and renderers | Pin compatible builds independently. Test cached UI clients and API negotiation in both update orders. [Renderer upgrades](../packages/kalinka-server/src/kalinka_server/upgrade_route.py) can precede Core. Include remote peers, offline devices and their timers. Defer incompatible changes until a bridge version supports both ends. |
| Supervisor and recovery worker | Keep the repair path outside Core's environment and upgrade it separately. Ensure the installed recovery reader understands the new journal before enabling that migration. A broken Supervisor needs an independent recovery entry point. |

The installer fixture returned success with held UPnP, an absent asset and a
simulated dependency repair removing Local Files in separate runs. Compare actual
installed membership against the full plan before opening any store.

### Protect the first write

1. Acquire one maintenance lock across all writers, including
   [Debian updates](supervisor-system-updates.md). Record a baseline while Core
   works. Validate the candidate against disposable copies or fixtures without
   touching live data. Verify mounts and free space per filesystem for staging,
   checkpoints, SQLite journals and growth. Stop playback and drain workers.
2. Persist a root-owned operation journal and boot-time startup guard before
   changing packages. The [server post-install script](../packages/kalinka-server/DEBIAN/postinst)
   and triggers can request restarts. A persistent systemd
   `ConditionPathExists=!/var/lib/kalinka-recovery/in-progress` guard worked
   for Core in the test. Cover every actual writer, including direct starts,
   timers and maintainer scripts. The condition alone only governs unit starts.
3. Save a consistent checkpoint of authoritative data with writers stopped.
   Use SQLite backup or a verified quiescent snapshot including uncheckpointed
   WAL data. Keep keys private, preserve ownership and test readability. For a
   mixed store, use a tested logical export with all referenced IDs or budget
   for a full copy. Block destructive changes when neither is possible.
4. Record the point of possible incompatible writes **before** invoking any such
   code. Check version bounds before normal startup, including plugin setup.
   Give each store a migration ledger with step ID, checksum and progress.
   Commit the SQLite change and its progress together. For files use a validated
   temporary file, fsync, atomic replacement and directory sync. Reconcile
   progress across stores on restart. A single SQLite transaction cannot cover
   separate databases, JSON, package scripts and remote devices.
5. Prefer adding fields, reading both representations and migrating in bounded,
   repeatable batches. Retire an old representation only after supported upgrade
   paths can read the new one. This allows breaking changes without maintaining
   duplicate data forever. Test old writers for silent field loss before claiming
   compatibility. A later repair must handle partially completed migration steps.
6. Start in validation mode with scans, destructive cleanup and queued upgrades
   suspended. Compare effective settings, identities, imports, enabled sources,
   stores and renderer handshakes with baseline. Check SQLite integrity and
   foreign keys, decode records and resolve a sample track. Re-enable scanning
   only with valid sources. Mark a candidate confirmed after sustained health
   and successful use or explicit acceptance. Never start audible playback as
   an unattended test. Keep a failed candidate out of automatic retry loops.

## CLAP without a second library

Kalinka already separates [model generation, vector format and mood head](../packages/kalinka-plugin-localfiles/src/kalinka_plugin_localfiles/embedding_utils.py).
[Encoder digests](../packages/kalinka-plugin-localfiles/src/kalinka_plugin_localfiles/embedder/embedder_db.py) can retire one stage's jobs.
Today, [search](../packages/kalinka-plugin-localfiles/src/kalinka_plugin_localfiles/searcher/searcher_db.py) continues over previous vectors
during a replacement. Equal dimensions and a successful load say nothing about
whether two encoders map similar music to nearby points.

**Recommended default** — keep one audio and one text slot per track. Store
a small generation ID for each slot, referencing a manifest of encoder digest,
preprocessing, tokenizer, dimensions, normalization, quantization scale and
comparison space. Mark which query, audio, text and mood models were validated
together. Unknown combinations are incompatible. Verify custom files too.

| Change | Recompute and serve |
| --- | --- |
| Identical pipeline and bytes, new filename | Reuse validated slots and indexes. |
| Audio weights or decoding changed | Recompute audio, audio aggregates and dependent mood. Keep text if still compatible. Drop incompatible returning-track snapshots. Allow mixed audio generations only with explicit cross-generation quality tests. |
| Text weights, tokenizer or text preparation changed | Recompute affected text slots and aggregates. Keep eligible audio. A changed query encoder may also make audio search invalid until the paired model is available. |
| New joint comparison space | Invalidate both sides unless compatibility is proven. Disable cross-modal scoring and recommendations that depend on them. Continue metadata search. |
| Mood head or mood index only | Retain compatible embeddings. Reproject scores from audio for the new head and refresh its index. Suppress stale scores during the work. |
| Dimension, int8 scale or dtype changed | Change both format and model generation under the [current release rules](../scripts/clap_onnx_release.md). Invalidate affected blobs, typed indexes, aggregates, snapshots and downstream scores. Refuse unknown newer formats before opening for writes. |
| A share disappears, the model download fails, or inference is unavailable | Keep user data. Defer work for offline files. Verify models and run a small inference before switching. Preserve custom files and the last usable assets until verification. Report pending, deferred and failed counts separately. |
| sqlite-vec missing or index update interrupted | Treat index freshness independently of embedding jobs. Repair missing **and stale** rows for both modalities from validated blobs. Do not run inference solely to fix an index. |
| Another upgrade arrives mid-rebuild | Cancel superseded jobs. Reject late writes unless the job, file revision and requested generation still match. Continue from per-row state, including skipped generations and returning files. |

Switch the target generation and mark dependent indexes unavailable in one
durable step. Quiesce existing readers. Empty or recreate affected vector tables
before exposing them again. Populate them only from eligible slots. Filtering
after a nearest-neighbour query can lose valid results displaced by stale rows.
Gate direct blob reads, album and artist means, mood, mixes and cached results
too. Publish only verified aggregates and either show partial coverage or keep
the affected feature off until ready. Update each slot and job transactionally
with its index or a durable index-repair request. Use small batches, pause on
low disk and throttle during playback. Reuse freed SQLite pages. Budget for WAL
growth and staged model files even with one generation.

**Storage trade-off.** Two raw 512-dimensional int8 slots cost 1,024 bytes per
track. On 10,000 synthetic tracks, used SQLite pages grew from 2,785,280 bytes
to 15,269,888 with both blobs and 27,779,072 with both track indexes. Duplicating
that incremental layout would cost roughly **238 MiB per 100,000 tracks** or
**2.33 GiB per million**, before model files, snapshots, jobs, aggregates and
journals. This is an estimate from short test rows. Uninterrupted full search
in an incompatible new space requires extra storage or a delay before switching.
Make a second full index an explicit high-space option only if that availability
is worth the cost.

### What the probes established

| Experiment with the current code | Result |
| --- | --- |
| Replace audio digest, finish one of two tracks | KNN and album inputs included both old and new vectors. Restart reclaimed only the unfinished job. This tests eligibility, not actual model quality. |
| Change text digest only, then model generation | Two text jobs and zero audio jobs for the digest. A generation bump scheduled all four. |
| Write text blobs with vector updates disabled, then restore indexing and run the existing backfill | Zero pending text jobs, yet querying the exact new vector returned nearest distance 142.84 instead of zero. The current missing-row backfill targets track audio. |
| Change only the mood head version | Both tracks lost their old scores and kept both embeddings, as desired. |
| Mark a populated DB as future vector format 99 | With sqlite-vec present, [initialization](../packages/kalinka-plugin-localfiles/src/kalinka_plugin_localfiles/db_schema.py) treated the mismatch as a migration to 2. It cleared both kinds of vectors and left two stale mood scores. `PRAGMA user_version` is already used for vector format. Use a separate application schema ledger. |
| Force process exit after the first table drop, after clearing track blobs, or after the first table creation | The three states had 5, 0 and 1 of 6 vector tables. Two subsequent initializations recovered format 2, all six tables and two scheduled jobs. Track, favourite and history survived. |
| Abort the blob update with a SQLite trigger | Initialization returned normally with zero vector tables and the old format. Restart after removing the fault recovered. The UI needs a separate search health check. |

## Other persistent state

| Store or dependency | What the upgrade must preserve and verify |
| --- | --- |
| [Settings](../packages/kalinka-server/src/kalinka_server/config_overrides.py), [private key](../packages/kalinka-server/src/kalinka_server/device_secrets.py), server identity | Test legacy plaintext and sealed settings, absent or wrong key, disabled plugins, custom paths and credentials. Compare effective values privately. Refuse an unexpected fallback to defaults or a new identity. |
| [Local Files](../packages/kalinka-plugin-localfiles/src/kalinka_plugin_localfiles/input_module_db.py) | The library mixes rebuildable data with favourites, history, legacy playlist membership and ID mappings. Preserve aliases, renamed files, CUE boundaries and links from other stores. Prefer separating user records from derived indexes over time. |
| Storage, metadata and artwork | Check USB and network mount identities, roots, permissions and symlinks before pruning. Treat an offline source as unavailable. Reparse changed filename models, tags, ReplayGain, fingerprints and clustering selectively. Check album links. Preserve custom covers and distinguish downloaded caches. Never replace music. |
| [Collections](../packages/kalinka-server/src/kalinka_server/collections/store.py) | Preserve collection and entry IDs, order and duplicates. Decode each stored [track snapshot](../packages/kalinka-server/src/kalinka_server/collections/source.py) and verify references. An unavailable store can coexist with a running Core. |
| [Queue](../packages/kalinka-server/src/kalinka_server/state_keeper.py) and [renderer preferences](../packages/kalinka-server/src/kalinka_server/renderer_prefs.py) | Preserve queue order, mode, position, selected renderer, volume owner and ReplayGain. The queue writer truncates in place. Add atomic writes and versioned readers. Keep malformed originals before any fallback saves. |
| [DSP](../packages/kalinka-server/src/kalinka_server/dsp_profiles.py) and [renderer state](../packages/kalinka-renderer/README.md#state-on-disk) | Check EQ protobufs, working edits, FIR bytes and references, renderer identity, overrides and local filters. Verify capabilities and volume policy before restoring output. A remote cache is a separate failure domain. |
| [Jamendo](../packages/kalinka-plugin-jamendo/src/kalinka_plugin_jamendo/mood_search.py) and [shared MiniLM](../packages/kalinka-server/src/kalinka_server/text_embedder.py) | Jamendo already checks model ID and asset version. Ship a matched precomputed index, verify it before replacing the cache and disable semantic search on mismatch. Preserve custom indexes and normal browsing. |
| Other plugins and appliance settings | Inventory per-plugin credentials, sessions and private databases, Bluetooth pairing, device selection, network and share settings, timers and pending operations. Require a declared migration or isolate unsupported plugins. Revalidate external access without logging secrets. |
| [Supervisor backups](backup.md#storage-and-limits) | Full recovery includes the default Local Files DB and artwork and may itself be large. Custom paths need separate coverage. The archive omits device identity, encryption keys, models, installed packages, separate plugin sessions and OS state. The [worker](../packages/kalinka-supervisor/internal/control/backup.go) depends on Core's environment. Keep an independent recovery path. |

### Validation scope

- Used tagged sources for **5.17.0, 5.22.0, 5.24.0 and 5.25.1**. Initialized
  small Local Files fixtures twice with current code. Track, legacy playlist
  membership, history and favourite rows where supported survived. SQLite quick
  and foreign key checks passed. Generation 4 jobs were replaced. A matching
  generation 5 fixture scheduled no extra jobs.
- In a separate explicit `purge_all` test, the favourite survived but legacy
  playlist membership and play history disappeared before rescan. This was
  distinct from the server's `collections.db`. Avoid a full rebuild as an
  automatic upgrade repair.
- Wrote queues, collections and preferences with the four tagged server and SDK
  sources. Two reads with current code preserved the test order including a
  duplicate, decoded snapshots, queue index and repeat mode, renderer choice,
  volume control and ReplayGain. EQ profiles from the three later tags passed
  hash and protobuf decoding checks.
- 551 selected server, 269 Local Files and 31 Jamendo tests passed. Three
  bootstrap fixtures initially lacked `packaging` in their stand-in Python.
  The server selection passed with that module supplied on the test path.
  The tagged probes used the checkout's dependencies and synthetic data.
- These checks used synthetic vectors, no ONNX inference or listening tests.
  Process exits simulated interruption of vector DDL on a fixture marked as
  format 1. They did not simulate power loss on a card. Before rollout test
  supported Pi and PC images, large real libraries, read-only or full volumes,
  unplugged storage, wrong keys, corrupted stores, plugin failures, remote
  version skew, cached UIs and a corrective build installed mid-migration.
