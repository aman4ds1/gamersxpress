# Article images

An article can have a **hero image**: a photo or key art shown at the top of its page (with a
credit line under it), as a thumbnail on its card, and as the picture when the article is shared.
Without one, an article simply has no picture on the page; it still has the generated text cover
for sharing. Nothing about publishing depends on an image.

## The rules

- The picture is **our own copy** in `public/images/<slug>.webp`. It is never a link to someone
  else's server.
- Every hero has a **description** (for screen readers), a **credit** and a **license**.
- The license must be one of the kinds listed in `pipeline/config.yaml` under `images`:
  `Public domain`, `CC0`, `CC BY 4.0`, `CC BY-SA 4.0` (and the 3.0 and 2.0 versions), `Press kit`,
  `Steam store`, `Own work`, `Licensed`.
- **Never use a picture from another news outlet.** It is copyrighted, can bring a takedown notice
  and can get an AdSense application refused.
- **Any ordinary shape is fine, including a tall portrait photo** (a console standing upright is a
  portrait picture). The width must be between 0.5 and 3.5 times the height (`min_aspect` and
  `max_aspect` in `pipeline/config.yaml`); anything taller than 1 : 2 or wider than 3.5 : 1 is refused.
  A tall picture is scaled down to 1600 px high (`max_height`). The article page shows every hero in a
  centred frame at most 560 px tall, so a tall photo is shown whole and never pushes the text down, and
  cards show a portrait or square picture whole instead of cropping it.
- The picture must be at least 800 px wide. It is resized to at most 1600 px and compressed to
  under 400 KB.

## Where to find pictures you may use

- **Publisher and manufacturer press pages** (Sony, Microsoft, Nintendo, Capcom, NVIDIA, AMD...).
  They publish images for coverage. Use the license `Press kit` and put the press page in
  `--source-url`.
- **Wikimedia Commons.** Each file page shows its license and the author to credit. Use the
  matching license name, e.g. `CC BY-SA 4.0`, and the author as the credit.
- **Your own photos or screenshots:** license `Own work`.

## Add an image by hand

From the project folder (PowerShell):

```powershell
python -m pipeline.images add `
  --article src\content\articles\<slug>.md `
  --file C:\path\to\photo.jpg `
  --alt "A person holding the new console in a living room" `
  --credit "Nintendo" `
  --license "Press kit" `
  --source-url https://example.com/press-page
```

It resizes and converts the picture, strips camera data, writes `public/images/<slug>.webp` and adds
the `hero:` block to the article. Then check and publish both files:

```powershell
npm run check
git add src/content/articles/<slug>.md public/images/<slug>.webp
git commit -m "Add a hero image to <slug>"
git push origin main
```

The command refuses a license that is not on the list, a picture under 800 px wide, a description
that is too short, and anything that is not a readable picture. To change an image, run it again.
To remove one, delete the `hero:` block from the article and the file from `public/images/`.

## Checks

- `npm run check` (and the site check in GitHub) validates the shape of every `hero`.
- The pipeline's publish gate `hero` also checks that the file exists, its size and width match, its
  license is allowed, and it is small enough. An article that fails is not published.

## Automatic Steam art (PC game stories)

When a story's headline names a game that has a Steam store page, the pipeline fetches that game's
key art from Valve's public store data and attaches it as the hero, credited to the developer with
the license `Steam store` and a link to the store page. It happens on its own, with no extra model
calls and no keys.

- **Strict matching.** The Steam app's name must appear in the headline as a whole phrase, it must
  be a game (not DLC, a demo, a soundtrack or a bundle), and it must not carry an adult-only
  sexual-content descriptor. A one-word game name must also be a proper name the headline stands on.
- **Never an earlier game.** A name that is only the start of a longer title in the headline is
  refused: "Alan Wake" is not used for "Alan Wake 3 announced", and "Dragon's Dogma" is not used for
  "Dragon's Dogma 2" if the sequel is not on Steam.
- **Best picture first.** The wide library art, then up to three screenshots, then the page
  backdrop; the first one that is at least 800 px wide is used.
- **Never in the way.** If there is no match, no usable picture or a network problem, the article is
  published without a picture. A dry run never contacts Steam.
- **Safe fetching.** Only https links on Steam's own hosts are fetched; redirects and files over
  8 MB are refused.
- **Not a formal license.** The art belongs to the developers and publishers. Gaming sites use it to
  illustrate coverage of the game, but if you would rather not, set `images.steam.enabled: false`
  in `pipeline/config.yaml`. An article's picture can also be replaced by hand (see above) or removed.

The picture is committed with the article (draft pull request or direct publish) and removed again
by the Unpublish workflow.

### Check that the Steam art works

**1. Try any headline by hand** (needs internet; run it from the project folder):

```powershell
python -m pipeline.steam check "Path of Exile 2 launches on December 11, 2026" --entity "Path of Exile 2"
```

It prints every step (what it searched for, which Steam app matched, whether it is a game, each
picture it tried) and ends with one of:

| Last line | Meaning |
|---|---|
| `RESULT: working` | A picture was found and passes the publish check. It is saved under a temporary folder (or `--out`). |
| `RESULT: no picture for this headline` | Steam has no matching game, or no usable picture. Read the lines above to see why. |
| `RESULT: Steam could not be reached` | A network problem on your machine. Try again. |

The exit code is 0, 1 and 2 for those three. Try a headline that should match (a game on Steam)
and one that should not (a hardware story): the second must say "no picture".

**2. Look at a real run.** In GitHub open Actions, then Pipeline, then a run that wrote an article,
and search the "Run the pipeline" log for `steam:`. Each article logs its searches and the outcome.
The article itself then has a `hero:` block in its front matter, and its commit or draft pull
request contains `public/images/<slug>.webp`.

**3. Look at the live page.** An article with a hero shows the picture under its headline with
"Image: <developer> · Steam store".

On a Windows console that cannot show some characters (a Korean letter in a game or file name, for
example), the command shows `?` in their place and carries on.

If a story about a Steam game has no picture, run the command from step 1 with that article's
headline and send me the output.

## Automatic official trailer images (owner-approved, 2026-12-02)

When there is no Steam art, the pipeline looks for the **publisher's own trailer** embedded in the
story's source pages and uses its official YouTube thumbnail, credited to the publisher's channel
with the license `Official promotional image` and a link to the video. This is the same promotional
art gaming sites credit as "Image: Nintendo".

- **Only from the publisher.** The channel must be a known organization in `data/orgs.json`
  (Nintendo, Level-5, Embark Studios, ...) and must not be a news outlet from the source list
  ("Nintendo Life" is an outlet, "Nintendo of America" is the publisher). A picture from a news
  site is never used, and the credit always names where the picture really came from.
- **Only the right game.** The video's title must name the headline's game, every word in order,
  so a trailer for an earlier or different game is refused.
- **Only full size.** The 1280x720 thumbnail must exist and pass the normal checks (800 px minimum).
- **Safe fetching.** Only YouTube's oEmbed record and its thumbnail host are contacted; the source
  pages themselves are the ones the pipeline already fetched. If anything is unsure, no picture.
- **Order.** Steam art, then the official trailer image, then Wikimedia Commons, then a searched
  official trailer (below), then the category picture.

### Searching for the trailer (owner-requested, 2026-12-18)

When the source pages embed no usable trailer and Commons has no photo, the pipeline searches YouTube
for "<game> trailer" (the YouTube Data API, `search.list`). The search only finds candidates: each
result must still pass every rule above (a known publisher's channel, not an outlet; a title naming
the game; a full-size thumbnail). At most 2 searches per story, each 100 of the free 10,000 daily
quota units.

It needs the `YOUTUBE_API_KEY` secret (a Google Cloud API key with only the YouTube Data API v3
enabled). Without it the step is skipped and nothing else changes. The key is never written to logs.
Backfill uses the same step, so `python -m pipeline.backfill --upgrade` with the key set looks again
at articles that only have the category picture.

## Automatic Wikimedia Commons photos (hardware stories)

When a story in the hardware or tech category names a product that has its own category on
Wikimedia Commons (for example "PlayStation 5 Pro" or "Steam Deck"), a freely licensed photo from
that category is attached as the hero. Steam is tried first, then Commons. The credit line is the one
Creative Commons asks for: the photo's title, its author (linked to the Commons page) and the
license (linked to the license text).

It is deliberately strict, because a wrong picture is worse than none:

- **The category must be named exactly like the product** in the headline. "Nintendo Switch 2" never
  finds the original Switch's photos.
- **The category must be hardware.** Either the product is on the `trusted_products` list in
  `pipeline/config.yaml` (obvious consoles, controllers and handhelds such as "PlayStation 5 Pro" and
  "Steam Deck"), or one of the category's parents or grandparents is a hardware category (consoles,
  controllers, graphics cards...) and none of its direct parents is about games, people or companies.
  When you confirm a product's category exists on Commons, add its exact name to that list.
- **Never an older model.** A name followed by a number or model word in the headline ("Steam Deck"
  in "Steam Deck 2 teased", "PlayStation 5" in "PlayStation 5 Pro") is not looked up.
- **The photo must name the product itself:** every word of the product name must be in the photo's
  file title or description, and its text must not name a different model ("Steam Deck OLED" is
  never used for "Steam Deck").
- **Where photos come from.** The category itself. Only if none of its photos is usable, up to three
  of its subcategories that name the same product (never one for a different model, and never games,
  screenshots, accessories, repairs or similar).
- **Licenses:** public domain, CC0, CC BY and CC BY-SA, with a named author (except public domain
  and CC0). No NonCommercial or NoDerivatives licenses, no ported versions, nothing with a
  personality-rights restriction.
- **Plain photos only:** at least 1200 px wide, and not a logo, diagram, render, toy,
  cosplay, poster or box shot.
- **One product per photo.** A title with "comparison", "compared", "vs", "versus", "size", "beside",
  "alongside" or "together" is refused, and so is one that joins another maker's or platform's name to
  the product ("Steam Deck and ASUS Vivobook", "Steam Deck next to an Xbox controller"). The product's
  own maker in the title ("ASUS ROG Ally", "Nvidia GeForce RTX 4090") is fine. When several photos
  qualify, one whose title starts with the product's name is preferred.
- **Safe fetching:** only Wikimedia's own https hosts, no redirects, nothing over 8 MB.
- **Never in the way:** no match, no suitable photo or a network problem means no picture. A dry run
  never contacts Wikimedia.

Settings are in `pipeline/config.yaml` under `images.commons`: `enabled`, `categories` (which article
categories may get a photo), and `share_alike` (set it to `false` to use only public domain, CC0 and
CC BY photos).

### Check that the Commons photos work

```powershell
python -m pipeline.commons check "PlayStation 5 Pro price rises in Europe" --entity "PlayStation 5 Pro"
```

It prints every step (which category it looked for, its parents and grandparents and whether they
count as hardware, which subcategories it tried, why each unsuitable photo was skipped) and ends with `RESULT: working`, `RESULT: no photo for this headline` or
`RESULT: Wikimedia Commons could not be reached` (exit codes 0, 1 and 2). Try a console or
graphics-card headline that should find photos and one about a game that should not. Pass
`--category` to test another category.

Not every product has a Commons category with good photos, so many hardware stories will get no
picture. That is intended. You can always add one by hand (see above), including the new `--title`
and `--license-url` flags for Creative Commons credits:

```powershell
python -m pipeline.images add --article src\content\articles\<slug>.md --file photo.jpg `
  --alt "A PlayStation 5 Pro console" --credit "Jane Doe" --license "CC BY-SA 4.0" `
  --title "PlayStation 5 Pro console" --license-url https://creativecommons.org/licenses/by-sa/4.0/ `
  --source-url https://commons.wikimedia.org/wiki/File:Example.jpg
```

## Automatic pictures for every article

Each new article gets a picture, in this order, and the first one that passes its checks is used:

1. **Steam key art** when the headline names a PC game on Steam (see below).
2. **A Wikimedia Commons photo of the product.** First the product's own Commons category (hardware and
   tech), then a Commons search for the product name. Every photo must be freely licensed, at least 1200 px
   wide, and its own title or description must name the product. Settings: `images.commons` and
   `images.commons.search` in `pipeline/config.yaml`.
3. **GamersXpress's own picture for the article's category** (PC, PlayStation, Hardware and so on). These
   nine pictures are made by `python -m pipeline.default_images` and committed in `public/images/`, so
   they need no download. Their licence is "Own work". To change their look, edit that script, run it,
   and commit the new files.

A picture that fails its check is skipped, never a reason to hold back an article.

## Pictures for articles that were published without one

Articles published before the automatic picture steps have no picture. One command fixes them, using the same
steps a new article gets (Steam key art, then a Wikimedia Commons photo, then the category picture). Run it
on a computer with internet access, because Steam and Wikimedia are contacted:

```
python -m pipeline.backfill                  # look only: shows what each article would get, changes nothing
python -m pipeline.backfill --apply          # write the pictures and update the articles
```

Then check and publish the result:

```
npm run check
git add src\content\articles public\images
git commit -m "Add pictures to older articles"
git push origin main
```

- An article that already has a picture is never touched.
- `--upgrade` also looks again at articles that only have the category picture, in case a real photo can now be
  found. Use it after adding a game or product the lookup could not find before.
- `--slug <file name without .md>` limits it to one article (repeat it for several).
- `--verbose` shows every Steam and Commons step, which helps when a picture you expected is not chosen.
- A preview writes nothing into the site, and running `--apply` twice changes nothing the second time.
- If Steam or Wikimedia cannot be reached, every article gets its category picture. Run it again with
  `--apply --upgrade` once you are online.
