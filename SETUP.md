# Setup Guide — Anime-Hacker GitHub Profile README

This repository automatically fetches your GitHub activity via the GraphQL API v4, renders 6 self-contained animated SVGs in a Goku Black / Super Saiyan Rosé terminal theme, and injects them into `README.md`.

---

## 1. Create a GitHub Personal Access Token (`GH_STATS_TOKEN`)

The default `GITHUB_TOKEN` inside GitHub Actions can only access the current repository and public data. To read your **all-time contribution graph**, **private repositories**, **commits across repos**, and **full PR history**, create a dedicated token:

### Option A: Classic PAT (Recommended)
1. Go to **GitHub → Settings → Developer settings → Personal access tokens → Tokens (classic) → Generate new token (classic)**.
2. Give it a descriptive note (e.g., `profile-readme-stats`).
3. Select the following scopes:
   - `read:user` (profile & contribution calendar metadata)
   - `repo` (required to include private repositories in commit logs, PR history, and aggregate counts)
4. Click **Generate token** and copy the value immediately.
5. **SAML SSO note**: If any of your repositories belong to an organization that enforces SAML Single Sign-On, click **Configure SSO** next to the token and **Authorize** that organization.

### Option B: Fine-Grained PAT (Alternative)
1. Go to **GitHub → Settings → Developer settings → Personal access tokens → Fine-grained tokens → Generate new token**.
2. Set **Repository access** to **All repositories** (under your account).
3. Grant **Read-only** permissions for:
   - **Contents** (Read-only)
   - **Pull requests** (Read-only)
   - **Metadata** (Read-only — selected automatically)
4. Note: Fine-grained PATs may have limitations reading organization private contributions unless issued with organization approval.

---

## 2. Add the `GH_STATS_TOKEN` Repository Secret

1. Open your profile repository on GitHub (`Siddiq0075/Siddiq0075`).
2. Go to **Settings → Secrets and variables → Actions**.
3. Click **New repository secret**.
4. Name: `GH_STATS_TOKEN`
5. Value: paste the token you created in Step 1.
6. Click **Add secret**.

### Privacy Mode (`PRIVATE_DISPLAY`)
- By default, `PRIVATE_DISPLAY` is `masked`:
  - Private repos are **counted** in all totals, streaks, and the contribution heatmap.
  - In `commits.svg`, `prs.svg`, and the `README.md` fallback lists, private repo names become `private/████` and titles/messages become `[classified]` with no private URLs written.
- To show real private repo details (not recommended for public profiles), add a repository **Variable** (under **Settings → Secrets and variables → Actions → Variables**) named `PRIVATE_DISPLAY` with value `full`.

---

## 3. Add Your Avatar (`assets/face.png` or `assets/face.webp`)

1. Place your character image at `assets/face.png` (or `assets/face.webp`).
   - At build time, Pillow resizes it to at most `320px` wide and compresses it under `60 KB`, embedding it directly as a base64 `data:` URI inside `assets/generated/header.svg`.
2. If neither `assets/face.png` nor `assets/face.webp` exists, `render.py` logs a warning and renders an original dark hooded silhouette with glowing rose eyes instead.

---

## 4. Run Locally

Install dependencies (Python 3.11+):

```bash
pip install -r requirements.txt
```

### Preview Design Without a Token (`--sample`)
Render all 6 SVGs and update `README.md` markers using built-in mock data:

```bash
python scripts/render.py --sample
```

### Fetch Real Data & Render
Set your token and run both steps:

```bash
# PowerShell
$env:GH_STATS_TOKEN="ghp_your_token_here"
$env:GH_USERNAME="Siddiq0075"
python scripts/fetch_data.py && python scripts/render.py
```

```bash
# Bash / zsh
export GH_STATS_TOKEN="ghp_your_token_here"
export GH_USERNAME="Siddiq0075"
python scripts/fetch_data.py && python scripts/render.py
```

> **Note:** `fetch_data.py` writes raw API output to `data/data.json`, which is listed in `.gitignore` and must **never** be committed because it contains unmasked private repo metadata.

---

## 5. Trigger the GitHub Actions Workflow Manually

The workflow `.github/workflows/update-profile.yml` runs automatically every 3 hours and whenever `scripts/**` or `assets/face.*` change on `main`.

To run it manually right now:
1. Open your repository on GitHub and click the **Actions** tab.
2. Select **Update Profile README** in the left sidebar.
3. Click **Run workflow** → select `main` → **Run workflow**.
4. Once complete, it commits and pushes `assets/generated/*.svg` and `README.md` only if underlying profile data changed.
