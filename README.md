# SalesBot Setup and Execution Guide

SalesBot is a hybrid RAG (Dense AstraDB + Sparse BM25 Keyword Search) AI Sales Assistant. It retrieves product data and streams responses to customers in real-time.

## Prerequisites

- **Python**: version 3.11
- **Conda** (recommended) or **pip**
- **AstraDB Account** (for vector storage)
- **Groq Cloud API Key** (for Llama 3.3 model execution)
- **Hugging Face Hub API Token** (for generating embeddings)

---

## 1. Environment Setup

### Using Conda (Recommended)

1. Create a Conda environment and install Python:
   ```bash
   conda create -n salesBot python=3.11 -y
   ```
2. Activate the environment:
   ```bash
   conda activate salesBot
   ```
3. Install dependencies from `requirements.txt`:
   ```bash
   pip install -r requirements.txt
   ```

### Using pip and venv

1. Create a virtual environment:
   ```bash
   python -m venv venv
   ```
2. Activate the virtual environment:
   - **Windows (PowerShell)**:
     ```powershell
     .\venv\Scripts\Activate.ps1
     ```
   - **Windows (CMD)**:
     ```cmd
     .\venv\Scripts\activate.bat
     ```
   - **macOS/Linux**:
     ```bash
     source venv/bin/activate
     ```
3. Install dependencies:
   ```bash
   pip install -r requirements.txt
   ```

---

## 2. Configuration (`.env`)

Create or update the `.env` file in the root directory and ensure the following keys are correctly configured:

```env
CHATBOT_DB_URL="<your_astradb_api_endpoint>"
CHATBOT_DB_TOKEN="<your_astradb_application_token>"
GROQ_API="<your_groq_api_key>"
HUGGINGFACEHUB_API_TOKEN="<your_huggingface_api_token>"
```

---

## 3. Knowledge Base Construction

To build the knowledge base hybrid retriever cache, make sure you have ingested the product catalog first:
```bash
python ingest.py
```
*(Ensure `bm25_corpus.pkl` is generated in the root directory)*.

---

## 4. Running the Chatbot

Start the FastAPI application using Uvicorn:

```bash
uvicorn main:app --reload
```

Once started, open your web browser and navigate to:
```
http://127.0.0.1:8000
```

---

## 5. Streaming & Interface Design

- **Real-Time Streaming**: The bot streams answers directly to the user interface character-by-character.
- **Dynamic Loader**: When you ask a query, the loader displays and blurs the screen. The screen automatically unblurs and the loader disappears as soon as the first character/chunk is generated.
- **Stdout Flushing**: The backend logs are flushed in real-time with `flush=True` in the terminal output.

## Admin console

Sign in at `/admin/login` with the admin ID and password you set in the environment:

```
ADMIN_ID=your-admin-id
ADMIN_PASSWORD=a-long-unique-password
```

For better security, store a hash instead of the password: set `ADMIN_PASSWORD_HASH` to an Argon2 hash (generate one with `python -c "from app.security import hash_password; print(hash_password('your-password'))"`) and remove `ADMIN_PASSWORD`. Sessions last 8 hours (`ADMIN_SESSION_MINUTES`) and end if the credentials change. Sign-in attempts are rate-limited and recorded in the audit log.

Optionally, `ADMIN_EMAILS=a@example.com,b@example.com` also gives those registered users access, and admins can promote other verified users from **Users → Manage → Make admin**.

The console shows platform statistics, and lets admins search, suspend, reactivate, promote, delete and email password-reset links to users, view bots, revoke API keys, and read an audit log of every admin action. Chat content is never shown, only counts.

Safety rules: admins can't suspend, demote or delete themselves, an admin must be demoted before being suspended or deleted, accounts listed in `ADMIN_EMAILS` can only be removed from that variable, and at least one admin always remains. Suspended users are signed out immediately and their API keys stop working.
