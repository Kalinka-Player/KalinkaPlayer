# Rating Smart Search results

This tool checks how well Smart Search finds music in **your** library, and whether a new Kalinka release finds it better or worse. You run a list of searches, rate what comes back in a spreadsheet, and get a short report.

The tool only reads from Kalinka. It doesn't play, queue, change or upload anything, and nothing leaves your computer unless you send it yourself.

## What you need

- Kalinka with Smart Search turned on. Its address is usually `http://kalinka.local:8000`; if that doesn't work, use the IP address your router shows for it, for example `http://192.168.1.20:8000`.
- A computer on the same network with Python 3.9 or newer:
  - **Windows:** install it from [python.org](https://www.python.org/downloads/). The command is `py`.
  - **macOS:** run `python3 --version` in Terminal. If Python is missing, install it from python.org.
  - **Linux:** `python3` is usually installed already.
- Excel, LibreOffice Calc, Numbers or Google Sheets.

Make a new folder and download [`smart_search_review.py`](smart_search_review.py) into it (on GitHub, use **Download raw file**). Then open a terminal in that folder. On Windows, right-click the folder and choose **Open in Terminal**. On macOS, drag the folder onto the Terminal icon.

The commands below use `python3`. On Windows, type `py` instead.

## 1. Run the searches

```sh
python3 smart_search_review.py run --server http://kalinka.local:8000
```

This runs 15 example searches and writes two files: `review-<date>-<time>.csv`, the sheet you rate, and a `.json` file with the same name that records Kalinka's version, its search settings and the timings. Keep the two files together.

To use your own searches, write one per line in a text file. You can start from the examples:

```sh
python3 smart_search_review.py example-queries > my_queries.txt
python3 smart_search_review.py run --server http://kalinka.local:8000 --queries my_queries.txt
```

## 2. Rate the results

Open the `.csv` file. If Excel puts each row into a single column, which happens in countries that separate lists with `;`, open the file from **Data → From Text/CSV** instead and choose **Comma** as the delimiter. Each search has a row for each of its first 10 results (`kind` = `result`). Fill in the `rating` column:

| rating | meaning |
|---|---|
| `2` | clearly fits the search |
| `1` | partly fits, a reasonable match |
| `0` | does not fit |
| *(blank)* | you don't know the track or can't tell. A blank isn't counted against Smart Search |

The `comment` column is optional.

If a track you expected didn't come up, fill in the empty `missing` row under that search with its title and artist, and its album if you know it. For more than one missing track, copy the row. Leave the rating blank for a track that clearly fits, or put `1` if it only partly fits. A search that found nothing has one `no results` row, and a search that failed has one `failed` row. Neither needs a rating.

Save the sheet in CSV format. In Excel, choose **CSV UTF-8 (Comma delimited)**. In LibreOffice, choose **Keep current format**.

## 3. Make the report

```sh
python3 smart_search_review.py report review-20261216-140301.csv
```

This writes `review-20261216-140301-report.md`, which opens in any text editor, and `judgments.json`, which keeps every rating you've given so far. Anything the tool couldn't read, such as a rating of `3`, is listed at the end of the report.

What the scores mean:

- **P@10:** the share of the first 10 results rated 1 or 2.
- **Hit rate:** the share of searches with at least one such result.
- **MRR:** how high the first good result is: 1 means first place, 0.5 means second.
- **nDCG@10:** grades and order together. 1 means the best order possible for every track you've said fits, including tracks you added as missing.

When a search still has unrated results, it gets two values: the first counts the unrated results as not fitting, the second as fitting. The **complete queries** column only uses searches where you rated every result.

Example (the ratings are illustrative):

```
| | complete queries (n=1) | all answered queries (n=3) |
|---|---|---|
| P@10 | 0.80 | 0.37 – 0.83 |
| Hit rate @10 | 1.00 | 0.67 – 1.00 |
| MRR | 1.00 | 0.67 – 1.00 |
| nDCG@10 | 0.87 | 0.64 – 0.81 |
| Latency, median / 90th percentile | 166 ms / 183 ms | |
```

## 4. After a Kalinka update

Run step 1 again in the same folder, with the same searches. Tracks you've already rated for a search come pre-filled and say `rated before`, so you only need to rate the rows that say `new: please rate`. Then compare the two runs:

```sh
python3 smart_search_review.py report review-NEW.csv --compare review-OLD.csv
```

The comparison only scores searches whose first 10 results are all rated in both runs. Rating more tracks can't look like an improvement in the search. The report also shows, for each search, how many results moved up or down, which are new, and which dropped out.

## Sharing your results

The report contains your searches, the scores, Kalinka's version and its search settings. It doesn't contain addresses, folder paths or track names. The `.csv` and `judgments.json` files do list titles, artists and albums from your library, so share them only if you're happy to. To send results, [open an issue](https://github.com/Kalinka-Player/KalinkaPlayer/issues/new/choose) and attach the report.

## Helping with the models

Smart Search's models are trained in a separate, private repository. If you'd like to help with training, for example with ratings, data or code, contact the maintainer first by opening an issue. Please don't send music or data before you've been asked to.
