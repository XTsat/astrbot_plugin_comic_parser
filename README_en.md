<div align="center">
<img src="logo.png" alt="Comic Parser" width="160" />
<h1>Comic Parser</h1>
<p><strong>Multi-channel comic downloader with built-in search: find a work, download the whole comic, then pack and send it in one pipeline — optional password encryption</strong></p>
<p><sub>jmcomic &nbsp;&nbsp; nhentai &nbsp;&nbsp; search &nbsp;&nbsp; image search &nbsp;&nbsp; wnacg</sub></p>
<p><a href="README.md">中文</a> &nbsp;/&nbsp; <strong>English</strong></p>
</div>

## Supported platforms

| Platform | Command | Work page | Search | Rankings | Chapters |
|----------|---------|-----------|--------|----------|----------|
| JM (Jinman Tiantang) | `/jm` (`/jmcomic`) | `https://18comic.vip/album/<ID>` | ✅ | day / week / month / all | ✅ |
| nhentai | `/nh` (`/nhentai`) | `https://nhentai.net/g/<ID>/` | ✅ | day / week / month / all | — |
| PicaACG | `/pica` (`/picacg`) | `https://manhuapica.com/comic/<ID>` | ✅ | day / week / month | ✅ |
| Hanime1 manga | `/hm` (`/hanime1`, `/ha`, `/hanime`) | `https://hanime1.me/comic/<ID>` | ✅ | day / week / all | — |
| WNACG | `/ssmh` (`/wnacg`, `/wn`) | `https://www.wnacg.site/photos-index-aid-<ID>.html` | ✅ | week / month / all | ✅ |
| E-Hentai | `/eh` (`/ehentai`) | `https://e-hentai.org/g/<gid>/<token>/` | ✅ | day / week / month / all (all resolve to "currently popular") | — |

- The homepage is the domain of the work-page link; find a work on the site, open its page, swap the `<ID>` for the ID in the link and send it to the bot. An E-Hentai ID has two parts, `gid:token`.
- Every platform can be switched off separately under "channels" in the plugin settings; a disabled one reports itself as disabled.
- PicaACG has no anonymous access, so an account is required in its channel settings; E-Hentai serves 1280px resampled images without a cookie and originals once a cookie is added (charged against the site quota).

## Features

- **Just paste the link**: `/comic <link>` figures out the site on its own and downloads the whole comic, so you do not have to remember a command per platform
- **Download by ID**: use a channel command (`/jm`, `/nh`, `/pica`, `/hm`, `/ssmh`, `/eh`) when you already have the ID
- **Search right in the chat**: `/jm sou <keyword>` searches one platform, `/comic sou <keyword>` searches every platform that supports search; reply with the number of a hit to download it, and page through longer result sets
- **Find a work from a screenshot**: `/comic 搜图` plus an image (a bare image with no argument works too); every hit comes with a ready-to-send download command. When a work exists in several languages only the Chinese version is listed by default
- **Rankings**: `/comic 排行` collects every platform at once, `/jm 排行` shows one; pick daily / weekly / monthly / all-time, and a platform that lacks that window falls back to the nearest one and says so. Overlong serials are filtered out by default (page and chapter caps are configurable) — download a long work directly by its ID instead
- **Rankings as an image** (optional): render one page of a leaderboard as a card (cover grid, rank badges, title/author); the all-channel board puts every platform into one image
- **Download only some chapters**: `/jm <ID> 章节` lists the chapter table, then `/jm <ID> 章节 1-20` downloads just those (also `3`, `100-`, `最新5`, `1-5,9`); a default range can be set in the settings
- **Unified packing**: every download becomes a ZIP archive, a PDF or a long vertical image, or can simply stay on disk; a format word at the end of the command overrides it for that one download
- **Encryption**: set one pack password and it applies, ZIP with AES and PDF with AES-256
- **Title mapping**: every channel shares one replacement table, with selectable scopes for packed output, search results, image-search results, text and image rankings, and work details, chapter lists and download summaries; only packed output is selected by default
- **Visible progress**: the bot reacts on your command message by default (downloading → done / failed), and you can switch to text progress or turn it off
- **Pause at the deadline, resume later**: a request that runs too long stops and keeps the images it already fetched, and `/comic retry` continues from there; `/comic retry 全部` picks up every interrupted comic at once
- **Queueing and limits**: a global concurrency limit plus per-comic timeout and retry, so several users cannot overload the host
- **Session control**: whitelist / blacklist decide who may download, debounce stops the same comic being requested twice, and a separate work-ID blacklist blocks specific comics
- **Fastest domain first**: with several site domains or image hosts, the plugin picks the fastest one before downloading
- **Cover image after each download** (off by default): turn on "Censor the cover" to blur the explicit parts, let a cover rejected by the platform be re-censored and resent, and have covers recalled automatically after a few seconds
- **Group files**: finished files go into the target folder of the group's files; when a filename is rejected, the plugin retries with a neutral name containing only the ID
- **Comic downloader panel** (plugin details page): four tabs — censoring test, model downloads, status (including the channel check) and settings — sharing the same implementation as the chat commands
- **Maintenance commands**: `/comic test` (visits every channel and checks dependencies plus config conflicts), `/comic stats` (download counters) and `/comic clean` (removes expired temporary artefacts), all admin-only
- **Let the model download for you** (optional): with "AI tools" enabled, say "search XX", "download result 2" or "download this link" and the model calls the search and download tools; a clear request starts right away, an unclear one asks for confirmation first, and the finished file is sent as usual

## Commands

> Every group below uses `/jm` throughout: replace `/jm` with `/nh`, `/pica`, `/hm`, `/ssmh` or `/eh` for another platform — the syntax is identical. `/comic` is the cross-platform entry point.

### Download

| Command | Permission | Description |
|---------|------------|-------------|
| `/comic <link>` | Everyone | Paste a work page link; the site is detected and the whole comic downloaded; an optional format word may follow |
| `/jm <ID or link>` | Everyone | Download the whole work by ID; the command is only an entry alias, so a link to another site after it still goes by the link |
| `/jm <ID or link> 章节` | Everyone | List this work's chapters (number, title, page count) plus the syntax for downloading only some of them (also `章`, `chapter`, `ch`) |
| `/jm <ID or link> 章节 <range>` | Everyone | Download only the given chapters; the pack and the summary cover just those: `3`, `1-20`, `-20` (first 20), `100-`, `最新5` (last 5), `1-5,9`; an out-of-range request tells you how many chapters there are |
| `/jm <ID or link> <format word>` | Everyone | Override the pack format for this one download: `zip` / `pdf` / `long_img` / `none` (keep on disk only), and the Chinese words `压缩包` / `文档` / `长图` / `本地` |

### Preview only

| Command | Permission | Description |
|---------|------------|-------------|
| `/jm <ID or link> 封面` | Everyone | Send only this work's cover, no download (also `cover`) |
| `/jm <ID or link> 简介` | Everyone | Reply with title, author, pages, size, chapter count and tags only, no download (also `信息`, `详情`, `info`) |

### Search and rankings

| Command | Permission | Description |
|---------|------------|-------------|
| `/jm sou <keyword>` | Everyone | Search this platform only; `sou` can also be written as `search`, `搜索` or `搜` |
| `/comic sou <keyword>` | Everyone | Search every platform that supports search at once; hits are numbered continuously |
| `/comic 搜图 [strict]` | Everyone | Drop a screenshot and find which work it comes from (also `图搜`, `img`, `以图搜`; a bare image works too); every hit comes with a ready-to-send download command |
| `/comic 排行 [日榜\|周榜\|月榜\|总榜]` | Everyone | Collect every platform's leaderboard (also `rank`, `榜`); without a window word the default from the settings is used |
| `/jm 排行 [日榜\|周榜\|月榜\|总榜]` | Everyone | Show this platform's leaderboard only; if it lacks that window it falls back to the nearest one and says so |

#### Search filters (`sou` only)

Add a type prefix before the search term; both positive and negative filters (prefix the field with `-`) are supported:

- `tag:` tag; `author:` author (also `artist:`); `actor:` character (also `character:`); `work:` title (also `title:`); `parody:` original work; `group:` circle; `language:` language
- The matching Chinese prefixes also work: `标签:`, `作者:`, `角色:`, `作品:`, `原作:`, `社团:`, `语言:`
- A prefix is only recognised at the start of a token, case-insensitive, with either a half-width or full-width colon. Quote values that contain spaces, e.g. `tag:"big breasts"`
- Any remaining words are still searched as ordinary keywords, so a type condition and extra keywords can be combined

Coverage: JM supports native filtering for `tag` / `author` / `actor` / `work` and E-Hentai supports all seven fields through its native syntax; the other platforms only accept a single keyword upstream, so they search by keyword and say so in the results, and exclusions have no effect there. A JM field search can only target one field at a time and falls back to its general search with a note when several conditions are present.

### Results and paging

| Command | Permission | Description |
|---------|------------|-------------|
| `/comic <number>` | Everyone | Download the hit with that number from the latest search or leaderboard, from the platform it belongs to |
| `/comic 下一页` | Everyone | Turn to the next page of the latest list (search or leaderboard) in this session; also `next`, `下页`; `/jm 下一页` works the same |
| `/comic 上一页` | Everyone | Go back one page; also `prev`, `previous`, `上页`; `/jm 上一页` works the same |

### Task control

| Command | Permission | Description |
|---------|------------|-------------|
| `/comic stop` | Everyone | Cancel this session's downloads, including queued ones (also `取消`, `停止`); admins can add `全部` to cancel every session |
| `/comic status` | Everyone | Show running and queued requests, read-only (also `状态`, `队列`); admins can add `全部` |
| `/comic retry` | Everyone | Continue the last comic of this session after a pause, interruption or failure (also `重试`, `继续`); add `全部` to pick up every interrupted one, optionally with a format word |

### Help and sites

| Command | Permission | Description |
|---------|------------|-------------|
| `/comic help` | Everyone | Command cheat sheet plus current channels, format, password and progress settings (also `/漫画帮助`, `/comichelp`) |
| `/comic site` | Everyone | Each platform's homepage and a sample work-page link (`<ID>` placeholder) (also `/漫画网站`, `/comicsites`) |

### Maintenance (admins)

| Command | Permission | Description |
|---------|------------|-------------|
| `/comic test` | Admins | Visit every enabled channel, report availability, latency and route, and check dependencies plus config conflicts; `/comic test <channel> <ID or link>` tests one (also `自检`, `体检`, `健康`) |
| `/comic stats` | Admins | Download counters for all time and for this run, broken down by channel (also `统计`, `数据`) |
| `/comic clean` | Admins | Remove temporary artefacts that have already expired under the current settings; downloads in progress and unexpired breakpoints are left alone (also `清理`, `清缓存`) |

- `/comic` only accepts a full link or a number from the latest search: a bare ID or a PicaACG `pica://` share cannot tell which site it belongs to, so use the matching channel command. Channel commands do not pin the site either: a nhentai link after `/jm` downloads that nhentai gallery, and the download summary states which site was actually used.
- A format word goes at the very end of the command, affects that download only and never changes the settings; while searching with `sou`, a trailing word still counts as part of the keyword.
- Search hits use two lines each: the title (with the author) first, the ID second, with page count and size after the ID (the size is estimated and marked with 约). The footer shows one `send /comic 1 to download hit 1` example. Numbers stay valid for 10 minutes and continue across pages.
- Result messages can also be answered by quoting them and replying with just a number: search, image-search and leaderboard results are often converted into images by the platform, so the commands in the text cannot be copied. Quoting that message and replying `1` is equivalent to `send /comic 1`. Only a quote of the bot's own recent message counts, so numbers typed by other members never trigger a download; turn off "Quote a result and reply a number to download" under Search to disable it.
- Leaderboards share the "reply with a number" and "previous / next page" entries with search: whichever list came last is the one they refer to. Each platform keeps its own ranks, never merged into one cross-site order, and leaderboard numbers belong to the current page and stay valid for 10 minutes.
- An E-Hentai ID has two parts, gid and token (e.g. `4306312:0123456789`); `gid:token`, `gid/token` and `gid-token` are all accepted, and copying the gallery link from the address bar is easiest. A search hit is not a promise that it can be downloaded (it may need a login, be delisted, or be region-locked).

Examples:

```
/comic https://nhentai.net/g/123456/      # pasting a link is the quickest way; the site is detected
/jm 123456                                # a bare ID works as well
/jm sou tag:"big breasts" -tag:NTR        # search JM only, with a filter
/comic sou tentacles                      # search every platform that supports search
/comic 1                                  # download hit 1 by its number
/comic 排行                               # the weekly leaderboard of every platform
/jm 排行 日榜                              # the daily leaderboard of JM only
/jm 123456 章节                            # list the chapters of this work
/jm 123456 章节 1-20                       # only the first 20 chapters
/jm 123456 pdf                            # export this one as PDF; the settings stay unchanged
```

#### AI tools (optional)

On an AstrBot build with model tools (function-calling), enable "AI tools" in the settings and talk to the bot in plain language:

- "search <keyword>" — the model calls search and returns a numbered list
- "download result 2" / "download this link" — a clear target starts at once; an unclear one asks for confirmation first
- finished files are still sent by the plugin; `/comic status` lists the job and `/comic stop` cancels it

Off by default; AI-triggered downloads obey the same whitelist / blacklist, work-ID blacklist and debounce rules.

## Configuration

### Download channels

<details>
<summary>JM (Jinman Tiantang) channel options (11)</summary>

| Option | Type | Default | Description |
|--------|------|---------|-------------|
| Enable (`enable`) | bool | true | When off, `/jm` reports the channel as disabled |
| Client type (`client_type`) | string | api | API / Web / Custom API / Custom Web; `api` is more compatible, the web client is faster but region-restricted |
| Custom API domains (`api_domains`) | text | 4 common API domains | One per line, next one is tried on failure |
| Custom web domains (`html_domains`) | text | 7 common web domains | One per line, next one is tried on failure |
| Request timeout (`request_timeout`) | int | 30 | Timeout per request |
| Image format (`image_suffix`) | string | .jpg | Extension used when saving images |
| Per-request retries (`retry_times`) | int | 5 | Retries after a single failed request |
| Concurrent chapters (`max_concurrent_photos`) | int | 3 | Chapters downloaded in parallel |
| Concurrent images (`max_concurrent_images`) | int | 5 | Images downloaded in parallel per chapter |
| Use proxy (`use_proxy`) | bool | false | Uses the proxy chain plugin proxy → AstrBot proxy → direct; JM has domestic mirrors, so usually no proxy is needed |
| Retry directly when no images (`direct_fallback`) | bool | true | Over a proxy you may get the metadata but not a single image; when on, such an empty result is retried once without the proxy, for that download only |

</details>

### nhentai channel

<details>
<summary>nhentai channel settings (7)</summary>

| Option | Type | Default | Description |
|--------|------|---------|-------------|
| Enable (`enable`) | bool | true | When off, `/nh` reports the channel as disabled |
| Site domains (`site_domains`) | text | nhentai.net | One per line, next one is tried on failure; change this for a mirror |
| Image domains (`image_domains`) | text | empty | Empty means the image host list comes from the site (recommended); one per line otherwise |
| Request timeout (`request_timeout`) | int | 30 | Timeout per request; the site is far away for most networks, so keep it generous |
| Concurrent images (`max_concurrent_images`) | int | 5 | Images downloaded in parallel; the image host dislikes high concurrency, 3-8 works best |
| Retries per image (`retry_times`) | int | 2 | Retries for a single image |
| Use proxy (`use_proxy`) | bool | true | Most networks need one to reach nhentai |

</details>

### PicaACG channel

<details>
<summary>PicaACG channel settings (8)</summary>

| Option | Type | Default | Description |
|--------|------|---------|-------------|
| Enable (`enable`) | bool | true | When off, `/pica` reports the channel as disabled |
| PicaACG account email (`account`) | string | empty | **Required**: PicaACG has no anonymous access, so episode and image lists need a login |
| PicaACG password (`password`) | string | empty | A throwaway account is recommended; the password only lives in the plugin config |
| Signature key (`secret_key`) | string | public app key | Only change it if the upstream signing scheme changes |
| Request timeout (`request_timeout`) | int | 30 | Timeout per request; keep it at 15 or more |
| Per-request retries (`retry_times`) | int | 3 | Only server errors and rate limits are retried; 0 disables retries |
| Concurrent images (`max_concurrent_images`) | int | 5 | Images downloaded in parallel; 3-6 works best |
| Use proxy (`use_proxy`) | bool | true | Most networks need one to reach PicaACG |

</details>

### Hanime1 channel

<details>
<summary>Hanime1 channel settings (8)</summary>

| Option | Type | Default | Description |
|--------|------|---------|-------------|
| Enable (`enable`) | bool | true | When off, `/hm` reports the channel as disabled |
| Site domains (`site_domains`) | text | hanimeone.me, hanime1.me | One per line, next one is tried on failure; the comic section now lives on hanimeone.me, hanime1.me only keeps older works |
| Image host (`image_domains`) | text | empty | **Usually leave empty**: the host from the page is used and unreachable ones are swapped automatically; fill it only when none work |
| Reader proxy (`fetch_proxy`) | string | https://r.jina.ai/ | Pages are fetched through this public reader service by default (images still come straight from the image host); clear it to talk to the site directly |
| Request timeout (`request_timeout`) | int | 30 | Timeout per request |
| Concurrent images (`max_concurrent_images`) | int | 5 | Images downloaded in parallel; 3-8 works best |
| Per-request retries (`retry_times`) | int | 2 | Retries per image |
| Use proxy (`use_proxy`) | bool | true | A different proxy exit IP is usually what gets past Cloudflare |

</details>

### WNACG channel

<details>
<summary>WNACG channel settings (6)</summary>

| Option | Type | Default | Description |
|--------|------|---------|-------------|
| Enable (`enable`) | bool | true | When off, `/ssmh` reports the channel as disabled |
| Site domains (`site_domains`) | text | www.wnacg.buzz, www.wnacg.site | One per line; domains are speed-ranked before a download (cached for 10 minutes), and when probing is unavailable a domain silent for 8 seconds gets the next one tried in parallel. Change this when the site moves, without the `https://` prefix |
| Request timeout (`request_timeout`) | int | 30 | Timeout per request |
| Concurrent images (`max_concurrent_images`) | int | 4 | Images downloaded in parallel; 2-8 works best |
| Per-image retries (`retry_times`) | int | 2 | Retries per image |
| Use proxy (`use_proxy`) | bool | false | The site is reachable directly from mainland China in our tests; turn this on if it times out or is blocked |

</details>

### E-Hentai channel

<details>
<summary>E-Hentai channel settings (10)</summary>

| Option | Type | Default | Description |
|--------|------|---------|-------------|
| Enable (`enable`) | bool | true | When off, `/eh` reports the channel as disabled |
| Site domains (`site_domains`) | text | e-hentai.org, exhentai.org | One per line, next one is tried on failure; `exhentai.org` needs a cookie and is skipped without one |
| Use proxy (`use_proxy`) | bool | true | Most mainland networks need one to reach either site |
| Request timeout (`request_timeout`) | int | 30 | Timeout per request |
| Request interval (`request_interval`) | float | 1.0 | Minimum seconds between page requests; a smaller value can trigger a temporary ban |
| Concurrent images (`max_concurrent_images`) | int | 3 | Images downloaded in parallel; the site counts image quota per IP, so 2-4 works best |
| Retries per image (`retry_times`) | int | 2 | Retries after a server error or network hiccup; a spent quota (509) and a login wall are not retried — the download stops and keeps the breakpoint |
| Max pages (`max_pages`) | int | 0 | Pages per download, 0 means the whole gallery |
| Prefer originals (`download_original`) | bool | true | Only effective with a cookie: originals are tried first and charged at 10× the file size in MB; a failed original falls back to the page's 1280px version |
| Cookie (`cookie`) | string | empty | Account credential, do not leak; empty means anonymous 1280px resampled images. Fill `ipb_member_id` and `ipb_pass_hash` (plus `igneous` for exhentai), separated by semicolons, to fetch originals |

</details>

> The site's image quota is counted per IP: when it runs out the download stops and keeps its breakpoint, so `/comic retry` continues; a cookie does not bypass the quota of a shared exit IP.

### Sessions and limits

<details>
<summary>Sessions and limits (6 options)</summary>

| Option | Type | Default | Description |
|--------|------|---------|-------------|
| Whitelist sessions (`whitelist`) | list | empty | When non-empty, only these sessions may download or search; takes priority over the blacklist |
| Blacklist sessions (`blacklist`) | list | empty | These sessions cannot use download or search commands |
| Comic ID blacklist (`id_blacklist`) | list | empty | One entry per line: `123456` blocks that ID on every channel, `jm:123456` blocks it on that channel only, and a work link works too |
| Blacklist scope (`id_blacklist_actions`) | list | see default | Checkboxes: download / info / cover, tick what the blacklist blocks; download and cover are ticked by default |
| Blacklist reply (`id_blacklist_message`) | text | see default | The sentence sent when a hit is blocked; `{id}`, `{action}` and `{channel}` are available |
| Debounce seconds (`debounce_interval`) | int | 60 | Ignores repeated requests for the same comic within this window; 0 disables it |

</details>

### Download and network

<details>
<summary>Download and network (13 options)</summary>

| Option | Type | Default | Description |
|--------|------|---------|-------------|
| Proxy (`proxy`) | string | empty | Used by any channel that enables "use proxy" and by the pre-download probe; empty falls back to AstrBot's own `http_proxy`, else direct |
| Progress style (`progress_style`) | string | emoji | Reaction / text / off; the reaction mode stays silent when the backend cannot react (no text fallback) — pick "text" if you want written progress |
| Send download summary (`show_result_summary`) | bool | true | Turn off to send the file only, without the title / author / tags / image count / elapsed block |
| Concurrent downloads (`max_concurrent_tasks`) | int | 1 | Global limit; extra requests queue |
| Per-comic timeout (`timeout`) | int | 1800 | Seconds per download attempt before it fails and retries |
| Retry times (`retry_times`) | int | 2 | Retries after a failed download; 0 disables |
| Continuous download per request (`segment_timeout`) | int | 900 | Stops at the deadline and keeps a breakpoint; 0 disables segmentation |
| Breakpoint lifetime (`resume_ttl`) | int | 7200 | How long paused images are kept for resuming with `/comic retry`; 0 keeps none |
| Downloaded chapters by default (`chapter_default_range`) | string | empty | Applied when a command names no chapters, e.g. `1-20` or `最新5`; empty means the whole work |
| Chapter list size (`chapter_list_limit`) | int | 30 | How many chapters the `章节` listing shows; 0 lists them all |
| Estimated size per image (`estimate_image_kb`) | int | 320 | Used as pages × this value when no real size is available; channels have their own defaults, and this value applies to all of them only once you change it |
| Sample real size (`estimate_sample_enabled`) | bool | false | Fetch the first few images and use their average instead of the fixed value; costs one extra image download |
| Sample count (`estimate_sample_count`) | int | 3 | How many images to sample; 1 is easily skewed by a single large page |

</details>

### Packing and delivery

<details>
<summary>Packing and delivery (14 options)</summary>

| Option | Type | Default | Description |
|--------|------|---------|-------------|
| Pack format (`pack_format`) | string | pdf | ZIP archive / PDF / long vertical image / keep on disk only |
| Pack password (`pack_password`) | string | empty | One global password: ZIP uses AES, PDF uses AES-256; empty means no encryption, and a missing crypto dependency fails loudly instead of sending an unencrypted file. The finished file is also read back to confirm the password really took; if it did not, that run is dropped and nothing is sent |
| Filename template (`filename_template`) | string | id_short_title | Naming rule: "[short ID]title", "[ID]title", "title[ID]", "ID only", "title only", "custom" and the "+password" variants that put the password into the filename |
| Filename length limit (`filename_max_length`) | int | 100 | Maximum characters in the output filename; longer titles are shortened, and CJK titles are additionally capped by UTF-8 bytes |
| Custom filename template (`filename_custom`) | string | empty | Only used when "Filename template" is "custom", e.g. `{title}-{id_short}`; placeholders: `{title}`, `{id}` (full ID), `{id_short}` (short ID), `{author}` and `{password}` |
| Enable title mapping (`filename_sanitize`) | bool | true | Master switch for every channel: applies the title mapping rules only in the selected scopes. Turning it off disables all scopes and keeps the selections and rules for later use |
| Title mapping scopes (`filename_replace_scopes`) | list | ['package'] | Shared by every channel; select packed output (`package`), search results (`search`), image-search results (`image_search`), text and image rankings (`ranking`), or work details, chapter lists and download summaries (`info`). Only packed output is selected by default; deselect everything to disable mapping |
| Title mapping rules (`filename_replace`) | list | See defaults | Shared by every channel and selected scope: one `source=replacement` per line, replacing titles and authors in the output. Common rules are pre-filled, some with similar-sounding characters. Edit rows or paste multiple lines; an empty replacement deletes the word. Update previously saved lists manually. Only output changes; search keywords, work IDs, pack passwords and original data stay intact |
| Upload to group files (`upload_to_group_file`) | bool | true | After a group download the file goes into the target folder; group chats + OneBot only |
| Group file folder (`group_file_folder`) | string | 漫画 | Target folder name (case-insensitive); empty means the group file root |
| Auto-create group folder (`group_file_create_folder`) | bool | true | Create the folder when missing (bot must be admin/owner), else fall back to the root |
| Local save directory (`download_dir`) | string | downloads | Where "keep on disk only" mode stores the files |
| Delete local files after sending (`auto_delete_after_send`) | bool | true | Removes temporary output after delivery; local-only mode never deletes |
| Clean temp on startup (`clean_temp_on_start`) | bool | false | Emptying the temp directory at load clears leftovers from crashes, but it also wipes breakpoints |

</details>

### Cover and model

<details>
<summary>Cover and model (3 + 6 + 5 options)</summary>

**Cover**

| Option | Type | Default | Description |
|--------|------|---------|-------------|
| Send cover after download (`send`) | bool | false | Send one cover image before the packed file after every successful download |
| Send cover caption separately (`caption`) | bool | false | Send one extra message after the cover with this run's detection results only (explicitness and share covered) |
| Recall the cover after (`recall_seconds`) | int | 0 | Seconds before each cover image is recalled automatically; 0 keeps it. Needs a OneBot (aiocqhttp) endpoint |

**Censoring**

| Option | Type | Default | Description |
|--------|------|---------|-------------|
| Censor the cover (`censor.enable`) | bool | false | The local model automatically locates exposed areas and blurs only those. **If the model is missing or the run fails, no cover is sent** — an uncensored image is never posted |
| Censor style (`censor.style`) | string | mosaic | Mosaic / Gaussian blur / black bar |
| Mosaic block size (`censor.block`) | int | 14 | Larger blocks are blurrier; the blur radius is derived from it |
| Censor padding (`censor.padding`) | int | 12 | Expand every box so nothing leaks at the edges |
| Full-cover area threshold (`censor.full_area`) | float | 0.3 | Censor the whole cover once the union of boxes covers this share; 0 never does |
| Re-censor and resend when rejected (`censor.retry_strong`) | bool | true | When the platform drops the cover, censor the whole image again and resend once, only skipping if that fails too |

**Model and detection**

| Option | Type | Default | Description |
|--------|------|---------|-------------|
| Model preset (`model.preset`) | string | anime_n | One of ten, see "Preset reference" and "Model families" below; defaults to anime detection nano, which has the best recall and the smallest footprint on manga covers |
| Auto-download weights (`model.auto_download`) | bool | true | Fetch in the background at load time; skipped when present, failures are logged. Only downloads when both the cover and censoring switches are on |
| Custom download URL (`model.download_url`) | string | empty | Empty uses the plugin release and falls back to accelerator mirrors; multiple lines and `{filename}` supported |
| Detection threshold (`model.threshold`) | float | 0.03 | Confidence floor for censoring; lower is stricter and censors more |
| Inference size (`model.imgsz`) | int | 960 | Usually leave it alone: the shipped weights take a fixed 960 input, and any other value is treated as 960 with a log line |

**Preset reference**

| Preset | Full precision | int8 | Notes |
|--------|----------------|------|-------|
| nano (`n_*`) | 10MB | 3MB | Fastest, but coarser boxes and more whole-cover censoring |
| small (`s_*`) | 36MB | 10MB | About twice as fast as medium, slightly lower agreement |
| medium (`m_*`) | 77MB | 20MB | Most accurate realist preset; its int8 build is actually slower on CPU |

**Model families**

| Family | Presets | Classes | Best for | Source / licence |
|--------|---------|---------|----------|------------------|
| Realist (EraX) | `m_*` / `s_*` / `n_*` | anus, make_love, nipple, penis, vagina | Real photos, realistic art | [EraX-NSFW-V1.0](https://huggingface.co/erax-ai/EraX-NSFW-V1.0) (Apache-2.0), ONNX exported by this plugin |
| Anime detection (deepghs) | `anime_n` (12MB), `anime_s` (45MB) | nipple_f, penis, pussy | Manga pages, doujin covers | [anime_censor_detection](https://huggingface.co/deepghs/anime_censor_detection) (MIT) |
| Anime segmentation (01miku) | `anime_seg_n` (6MB), `anime_seg_m` (48MB) | anus, nipple, penis, vagina, pubic hair, female face, male face | Manga pages; tightest boxes | [anime-nsfw-segm-yolo26](https://huggingface.co/01miku/anime-nsfw-segm-yolo26) (MIT) |

The anime presets are trained on anime / doujin art only, so they recall clearly more manga covers than the realist presets and run more than ten times faster — that is why anime detection nano is the default. The trade-off is that the detection presets have no make_love class, so sex scenes are missed; the segmentation presets give tighter boxes and more classes, so pick one of those if you want less blurring.

</details>

### Probe before download

<details>
<summary>Probe before download (4)</summary>

| Option | Type | Default | Description |
|--------|------|---------|-------------|
| Enable probing (`enable`) | bool | true | Probes every candidate domain / image host at once and starts from the fastest; when off, candidates are used in the order you typed them |
| Probe timeout per candidate (`timeout`) | int | 10 | Probes run concurrently and a candidate that misses the deadline counts as slow; too short kills cross-border sites, too long wastes time |
| Slow node threshold (`min_speed`) | int | 150 | Candidates below this speed (KB/s) are ranked last but never dropped; 0 ranks by response time only |
| Ranking cache lifetime (`cache_ttl`) | int | 600 | Ranks are reused for the same candidate set within this window; 0 re-measures every time |

</details>

### Search

<details>
<summary>Search (9)</summary>

| Option | Type | Default | Description |
|--------|------|---------|-------------|
| Enable search (`enable`) | bool | true | When off, `/jm sou` and `/comic sou` report that search is disabled; downloading is unaffected |
| Per-channel search timeout (`timeout`) | int | 10 | Each channel is timed on its own; a channel that misses this deadline is skipped while the other results are still shown |
| Results per page, single channel (`page_size`) | int | 5 | Hits shown per page when searching a single channel |
| Results per page, all channels (`aggregate_limit`) | int | 8 | Maximum hits per page in an all-channel search, taken round-robin so one channel cannot fill the message |
| Result cache lifetime (`cache_ttl`) | int | 60 | Reuses the previous result for the same channel and keyword within this window; 0 disables caching |
| Search cooldown (`cooldown`) | int | 3 | Minimum seconds between two searches in the same session; 0 disables the limit |
| Quote a result and reply a number to download (`reply_index`) | bool | true | Quote the bot's result message and reply only a number (e.g. `1`) to download that entry; the `/comic` prefix form is unaffected |
| Auto-proxy retry on timeout (`auto_proxy`) | bool | true | Retries a timed-out channel once through the global proxy; has no effect without one |
| Extra time for auto-proxy retry (`auto_proxy_timeout`) | int | 15 | The retry has its own time budget and does not consume the per-channel timeout |

</details>

### AI tools

<details>
<summary>AI tools (8 items)</summary>

| Setting | Type | Default | Description |
|---------|------|---------|-------------|
| Enable AI tools (`enable`) | bool | false | Master switch; when off the model does not see the tools and normal commands are unaffected |
| Allow AI download (`download`) | bool | true | When off the model can search but cannot start a download |
| Allow AI search (`search`) | bool | true | When off the model cannot search comics |
| Allow AI rankings (`ranking`) | bool | false | When off the model cannot fetch rankings |
| Confirm before download (`require_confirm`) | bool | true | An unclear target returns a confirmation token first and downloads after the user agrees |
| Skip confirm when obvious (`skip_confirm_when_obvious`) | bool | true | An explicit download request with a clear target starts right away, saving a round trip |
| Confirmation TTL (seconds) (`confirm_ttl`) | int | 180 | How long a pending download token stays valid; it must be restarted after expiry |
| Max results returned (`max_results`) | int | 5 | How many search hits are returned to the model; too many crowd the context |

</details>

### Image search

<details>
<summary>Image search (10 options)</summary>

| Option | Type | Default | Description |
|--------|------|---------|-------------|
| Enable image search (`enable`) | bool | true | When off, `/comic 搜图` reports that it is disabled; keyword search and downloads are unaffected |
| Image search service URL (`base_url`) | string | see default | The default works out of the box; point it at a local reverse proxy if you run one |
| Reuse the download proxy (`use_proxy`) | bool | false | Off by default: datacenter or shared proxies tend to get a browser challenge, so turn this on only if direct access fails |
| Dedicated image search proxy (`proxy`) | string | empty | Empty means no proxy; when set it wins over "reuse the download proxy" |
| Minimum similarity (`min_similarity`) | float | 45 | Hits below this value are hidden; upstream returns dozens of hits for any image without a threshold of its own |
| Maximum works shown (`max_results`) | int | 5 | A work only takes one slot (language variants are merged) |
| Title length limit (`title_limit`) | int | 80 | How many characters of each title to show before an ellipsis; 0 disables truncation |
| Keep only Chinese when a work has several languages (`prefer_chinese`) | bool | true | When off, the highest-scoring variant wins and may be Japanese or English |
| Use strict mode by default (`strict_default`) | bool | false | Fewer false positives but may miss the work; override once with `/comic 搜图 普通` |
| Image search timeout (`timeout`) | int | 120 | Covers the upload plus the upstream lookup |

</details>

### Rankings

<details>
<summary>Rankings (11 + 3)</summary>

| Option | Type | Default | Description |
|--------|------|---------|-------------|
| Enable rankings (`enable`) | bool | true | When off, `/comic 排行` reports that rankings are disabled; search and downloads are unaffected |
| Default window (`default_board`) | string | week | Which window is used when the command has no window word |
| Per-channel timeout (`timeout`) | int | 15 | Each channel is timed on its own, and one that misses the deadline is skipped while the others still show |
| Ranks per page, single channel (`page_size`) | int | 10 | How many ranks a single-channel leaderboard shows per page |
| Ranks per channel, all channels (`aggregate_limit`) | int | 3 | How many top entries each channel contributes; sites rank by different metrics, so they are listed side by side instead of merged |
| Page cap (`max_pages`) | int | 300 | Works longer than this many pages stay out of the leaderboard and do not take a rank; 0 disables the cap |
| Chapter cap (`max_chapters`) | int | 10 | Works with more chapters also stay out; 0 disables it, and only channels that know their chapter count use it |
| Cache lifetime (`cache_ttl`) | int | 300 | Reuses the previous result for the same channel and window; the image version is kept per board period instead |
| Ranking cooldown (`cooldown`) | int | 3 | Minimum seconds between two leaderboard views in the same session; 0 disables the limit |
| Output (`output`) | string | text | Text can be downloaded by number; `image` renders cards; `both` sends the text first and the images after |
| Covers per card (`image.page_size`) | int | 6 | How many works one card holds on a single-channel board: 3 (3×1) / 6 (3×2) / 9 (3×3) |
| Columns (`image.columns`) | int | 3 | Three columns pack the most information; two columns make bigger covers for a single phone screen |
| Show author (`image.show_author`) | bool | true | When off, each cell shows only the title and page count |
| Show work ID (`image.show_id`) | bool | true | Writes the ID on its own line under each title, so you can still download by ID after the numbers expire |

</details>

## Others

### How leaderboard cards are produced

Leaderboard cards are rendered with **Pillow**, which ships with the plugin's dependencies. Two things are worth knowing up front:

- **A CJK font**: container images often only ship Latin fonts. The plugin looks in the plugin's `fonts/`, then the AstrBot data directory, then the system fonts, and **falls back to the text version** with a notice when none has Chinese glyphs; drop something like `Noto Sans SC` into the plugin's `fonts/` to ship your own.
- **Covers on a card** follow the "Censor the cover" switch. With no usable model only those covers are censored whole, so ranks and titles stay readable.

### How the cover features are powered

Cover censoring relies on a local YOLO detection model whose weights come from three upstream families (their presets, classes and licences are in the two reference tables under "Cover and model" in the configuration section):

- [EraX-NSFW-V1.0](https://huggingface.co/erax-ai/EraX-NSFW-V1.0) (realist, Apache-2.0)
- [deepghs/anime_censor_detection](https://huggingface.co/deepghs/anime_censor_detection) (anime detection, MIT)
- [01miku/anime-nsfw-segm-yolo26](https://huggingface.co/01miku/anime-nsfw-segm-yolo26) (anime segmentation, MIT)

A few things to keep in mind:

- **`.onnx` only**: the plugin uses ONNX builds exported from the upstream `.pt`; upstream ships only `.pt`, so **do not download one and drop it in**.
- **Three routes to the weights**: download them from the panel's "Model downloads" tab (auto / mirror only / origin only / custom); turn on "Auto-download weights" and let the plugin fetch them on load; or install your own `.onnx` under "Manual weight upload" (or drop it into the plugin's `models/` directly).
- **Updates wipe the weights**: they live in the plugin directory under `models/`, so uninstalling or updating from the marketplace removes them and you have to download them again.
- **`onnxruntime` is installed on demand**: it is not in `requirements.txt` (people who never censor do not need it), and while the cover and censoring switches are on every load checks for it and runs `pip install` in the background; if that cannot run, the plugin still sends files and just skips the cover.
- **No model, no cover**: censoring is off by default, so you can receive covers without any model (sent as-is); with it on a model is mandatory, and when the weights are missing or the run fails **that cover is not sent** and you get a notice — an uncensored image is never posted.

Tune it from the plugin details page: the "Comic Downloader Panel → Censoring test" tab scores any image you drop in (or a cover pulled from a channel), shows the boxes and how each style looks, with the threshold adjustable on the spot.

### Troubleshooting

**"Upload to group files" is on, yet the file arrives in chat or lands in the group file root?** Either the protocol backend cannot read the plugin's temp file (not the same machine or mounted directory), or the bot has no upload permission / the group has no target folder and one cannot be created (that needs admin or owner). The file is then sent in chat or to the root instead. QQ also moderates group file **names**: a sensitive word fails the whole upload (error code -134). The plugin first swaps common flagged words in the filename for harmless wording (adjustable or disable-able under "Packing and delivery"); if it is still rejected it retries once with a neutral name containing only the ID and reports the reason if that also fails.

**"Packing component not installed / encryption component not installed"?** The server is missing a dependency (PDF needs `pymupdf`, encryption needs `pyzipper`), not this work: the plugin stops **before** downloading anything, so you never burn a whole download. To get a file right away, append `zip` to the command (e.g. `/comic retry zip`); for PDF ask an admin to install the dependency and reload the plugin.

**The download finished but no file arrived — will `/comic retry` download it again?** When packing fails the images are already complete and kept in the resume directory, so `/comic retry` repacks those images directly: no re-download, and the site is not crawled again.

**Why does a JM search keep timing out?** A direct search can take 10–20 seconds while the per-channel timeout defaults to 10. Turn on "use proxy" in the JM channel settings (about 1–3 seconds in testing), raise the timeout to 15–20 seconds, or search just that platform with `/jm sou`.

**Downloads fail with "nhentai unreachable right now" and similar?** Usually a brief network or proxy hiccup, or the exit IP being flagged. The plugin auto-retries once; if it still fails, wait a minute and send `/comic retry`, or ask an admin to switch proxy routes / site domains. A "not found / removed" message means the work is really gone or the ID is wrong.

**Is the cover censored too much, or does something still show?** Tune "Detection threshold" and "Full-cover area threshold": when something still shows, lower the threshold, raise "Censor padding" or lower the full-cover threshold; when too much is covered, go the other way, and try blur or a black bar. With "Send cover caption separately" on, each caption reports that run's explicitness and coverage — tune against those numbers. If the cover never appears but the log reports a send failure, the platform classified it as explicit and dropped it: the plugin re-censors the whole image and sends it once more, and skips the cover if that fails too (the file itself is unaffected).
