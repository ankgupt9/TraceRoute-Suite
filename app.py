import streamlit as st
st.set_page_config(page_title="TraceRoute Suite", layout="wide")
import sys
import sqlite3
import os
import datetime
import asyncio
import traceback
import vertexai
import google.auth
from google.cloud import storage
from vertexai.generative_models import GenerativeModel, Tool
from vertexai.preview.generative_models import grounding as preview_grounding
from crawl4ai import AsyncWebCrawler

# On macOS, help WeasyPrint find Homebrew-installed libraries (GObject, Pango, etc.)
if sys.platform == "darwin":
    # Standard Homebrew paths for Apple Silicon and Intel
    for path in ["/opt/homebrew/lib", "/usr/local/lib"]:
        if os.path.exists(path):
            # This helps the dynamic linker find the .dylib files
            os.environ["DYLD_LIBRARY_PATH"] = f"{path}:{os.environ.get('DYLD_LIBRARY_PATH', '')}".strip(":")

WEASYPRINT_AVAILABLE = False
try:
    import weasyprint
    WEASYPRINT_AVAILABLE = True
except Exception:
    pass

FPDF_AVAILABLE = False
try:
    from fpdf import FPDF
    FPDF_AVAILABLE = True
except ImportError:
    pass

import pandas as pd

# --- STORAGE SPECS ---
STORAGE_DIR = "/mnt/storage" if os.path.exists("/mnt/storage") else "./local_storage"
DB_PATH = os.path.join(STORAGE_DIR, "traceroute_history.db")
PDF_DIR = os.path.join(STORAGE_DIR, "compiled_resumes")
GCS_BUCKET_NAME = "traceroute-asset-vault"
INPUT_RESUMES_PREFIX = "Inputs/"
OUTPUT_RESUMES_PREFIX = "Outputs/"

# Initialize Vertex AI
PROJECT_ID = os.getenv("GOOGLE_CLOUD_PROJECT")
DEFAULT_VERTEX_MODEL = os.getenv("VERTEX_AI_MODEL")
DATASTORE_ID = os.getenv("VERTEX_AI_DATASTORE_ID")
VERTEXAI_INITIALIZED = False

if not DEFAULT_VERTEX_MODEL:
    st.warning("⚠️ VERTEX_AI_MODEL is not configured. Set VERTEX_AI_MODEL in .env or your deployment environment.")

if not DATASTORE_ID:
    st.warning("⚠️ VERTEX_AI_DATASTORE_ID is not configured. Grounding will be unavailable.")

try:
    credentials, project_id = google.auth.default()
    PROJECT_ID = PROJECT_ID or project_id
except Exception:
    pass

if PROJECT_ID:
    try:
        # Match initialization location to the datastore location ('us')
        # This is critical for the grounding tool to resolve correctly.
        vertexai.init(project=PROJECT_ID, location="us")
        VERTEXAI_INITIALIZED = True
    except Exception as e:
        st.warning(f"⚠️ Vertex AI initialization failed: {e}")

if not PROJECT_ID:
    st.warning("⚠️ GOOGLE_CLOUD_PROJECT not set. Running in local-only mode. LLM and Cloud Storage features will be limited.")
elif not VERTEXAI_INITIALIZED:
    st.warning("⚠️ Vertex AI initialization failed. LLM features will be unavailable.")

os.makedirs(PDF_DIR, exist_ok=True)
os.makedirs(os.path.join(STORAGE_DIR, "Inputs"), exist_ok=True)

# --- INIT SQLITE ---
def init_db():
    print(f"Initializing database at {DB_PATH}...")
    # Increased timeout for Cloud Storage FUSE latency
    conn = sqlite3.connect(DB_PATH, timeout=30.0)
    cursor = conn.cursor()
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS application_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            company TEXT,
            position TEXT,
            source_url TEXT NOT NULL,
            pdf_filename TEXT,
            status TEXT DEFAULT 'IN_PROGRESS',
            date_created TEXT
        )
    """)
    conn.commit()
    conn.close()

init_db()

@st.cache_resource
def get_storage_client():
    try:
        return storage.Client(project=PROJECT_ID)
    except Exception as e:
        st.error("❌ Cloud Storage client initialization failed.")
        st.write(str(e))
        return None


def tailor_resume_with_llm(job_description):
    if not PROJECT_ID or not VERTEXAI_INITIALIZED or not DEFAULT_VERTEX_MODEL:
        return "⚠️ LLM tailoring unavailable: Vertex AI not configured or initialized. Please provide a mock resume instead."
    
    try:
        tools = []
        if DATASTORE_ID:
            # Retrieval and VertexAISearch are currently in the preview_grounding namespace
            retrieval = preview_grounding.Retrieval(
                source=preview_grounding.VertexAISearch(datastore=DATASTORE_ID)
            )
            tools = [Tool.from_retrieval(retrieval)]

        system_instruction = (
            "You are an expert executive career coach specializing in resume tailoring. "
            "Your task is to create a professional tailored resume based on a job description. "
            "CRITICAL: You MUST search the user's resume datastore for relevant information FIRST. "
            "Search for: work history, job titles, companies, achievements, skills, certifications, education, "
            "and any other relevant background information. "
            "Use the search tool to query the datastore multiple times with different keywords if needed. "
            "Only after gathering relevant information from the datastore should you create the tailored resume. "
            "Never hallucinate or invent information that is not in the datastore. "
            "The tailored resume must be rooted in the user's actual background data."
        )
        model = GenerativeModel(DEFAULT_VERTEX_MODEL, tools=tools, system_instruction=[system_instruction])

        prompt = f"""
I need you to create a professional tailored resume for this job opportunity.

CRITICAL: The very first line of your response MUST be the candidate's full name. Do not include any preamble.

STEP 1: SEARCH THE DATASTORE
First, search the resume datastore multiple times to gather the user's:
- Complete work history and job titles
- Companies and organizations they've worked for
- Key achievements and accomplishments
- Technical and soft skills
- Education and certifications
- Any other relevant background information

Use different search queries like:
- "work experience"
- "job history"
- "achievements accomplishments"
- "skills technical" 
- "education certifications"
- Any specific keywords relevant to the target role below

STEP 2: TAILOR THE RESUME
After thoroughly searching and gathering information, create a professional tailored resume that:
- Highlights relevant achievements that match the job requirements
- Uses actual information from the user's background (from the datastore search results)
- Tailors the presentation to emphasize fit for this specific role
- Is structured in standard professional resume format

Target Job Description:
{job_description}

Remember: Base everything on actual data from the datastore searches. Do not invent or hallucinate information."""
        response = model.generate_content(prompt)
        return response.text
    except Exception as e:
        return f"⚠️ LLM call failed: {str(e)}. Continuing with manual resume composition."

# --- GCS HELPERS ---
@st.cache_data(ttl=600)
def list_input_resumes():
    try:
        # 1. Try listing via FUSE mount first (more efficient, bypasses API auth for listing)
        input_mount_path = os.path.join(STORAGE_DIR, "Inputs")
        if os.path.exists(input_mount_path):
            files = [f"Inputs/{f}" for f in os.listdir(input_mount_path) if os.path.isfile(os.path.join(input_mount_path, f))]
            if files:
                return files

        # 2. Fallback to API call if mount is unavailable
        client = get_storage_client()
        if not client:
            st.error("❌ Cloud Storage unavailable. Please configure ADC or GOOGLE_APPLICATION_CREDENTIALS.")
            st.info("Run: `gcloud auth application-default login` or set GOOGLE_APPLICATION_CREDENTIALS.")
            return None
        bucket = client.bucket(GCS_BUCKET_NAME)
        blobs = bucket.list_blobs(prefix=INPUT_RESUMES_PREFIX)
        return [blob.name for blob in blobs if not blob.name.endswith('/')]
    except Exception as e:
        err_msg = str(e).lower()
        if "credentials were not found" in err_msg or "could not automatically determine credentials" in err_msg:
            st.error("❌ Google Cloud Application Default Credentials (ADC) not found.")
            st.info("If running locally, run: **`gcloud auth application-default login`**")
            st.info("If running in Docker locally, you must mount your credentials volume.")
        else:
            st.error(f"Error accessing Cloud Storage: {e}")
            st.write(f"Debug Info - Project ID: {PROJECT_ID}")
        return None

def upload_to_gcs(local_path, destination_blob_name):
    try:
        client = get_storage_client()
        if not client:
            # Fallback: just keep locally
            st.warning(f"⚠️ GCS upload skipped (no credentials). PDF saved locally at: {local_path}")
            return True
        bucket = client.bucket(GCS_BUCKET_NAME)
        blob = bucket.blob(destination_blob_name)
        blob.upload_from_filename(local_path)
        return True
    except Exception as e:
        st.warning(f"⚠️ GCS upload failed (running in local mode): {e}")
        st.info(f"PDF saved locally at: {local_path}")
        return True  # Don't fail the pipeline if GCS isn't available


def generate_pdf_with_fpdf(text, output_path):
    if not FPDF_AVAILABLE:
        raise RuntimeError("FPDF is not installed for PDF fallback generation.")
    pdf = FPDF()
    # Use minimal margins to provide more horizontal space
    pdf.set_auto_page_break(auto=True, margin=10)
    pdf.add_page()
    
    # Robust font loading: Use a system font for better character support
    try:
        if sys.platform == "darwin": # macOS path
            font_path = "/System/Library/Fonts/Supplemental/Arial.ttf"
            if os.path.exists(font_path):
                pdf.add_font("Arial-Unicode", "", font_path)
                pdf.set_font("Arial-Unicode", size=9)
            else:
                pdf.set_font("helvetica", size=9)
        else:
            pdf.set_font("helvetica", size=9)
    except Exception:
        pdf.set_font("courier", size=9)
    
    # Process text line by line, wrapping long lines
    max_line_length = 100  # Characters per line before wrapping
    for line in text.splitlines() or [""]:
        # Wrap long lines to avoid "Not enough horizontal space" error
        if len(line) > max_line_length:
            # Break long lines into chunks
            for i in range(0, len(line), max_line_length):
                chunk = line[i:i + max_line_length]
                try:
                    pdf.multi_cell(0, 4, chunk)
                except Exception:
                    # If multi_cell fails, use write with manual breaks
                    pdf.write(4, chunk)
                    pdf.ln()
        else:
            try:
                pdf.multi_cell(0, 4, line)
            except Exception:
                # Fallback: use write instead of multi_cell
                pdf.write(4, line)
                pdf.ln()
    
    pdf.output(output_path)


def generate_pdf_from_text(text, output_path):
    html_content = f"<html><body><pre style='white-space: pre-wrap;'>{text}</pre></body></html>"
    if WEASYPRINT_AVAILABLE:
        try:
            weasyprint.HTML(string=html_content).write_pdf(output_path)
            return
        except Exception as e:
            st.warning(f"⚠️ WeasyPrint generation failed, falling back to FPDF: {e}")

    if FPDF_AVAILABLE:
        generate_pdf_with_fpdf(text, output_path)
        return

    raise RuntimeError(
        "No PDF backend available. Install WeasyPrint system dependencies or add fpdf2 to your environment."
    )

st.title("🛰️ TraceRoute Executive Career Suite")
st.info(f"Using Vertex AI model: `{DEFAULT_VERTEX_MODEL or '<not set>'}`")

tab_resumes, tab_history, tab_apply = st.tabs(["📄 Input Resumes", "📊 Historical Applications", "🚀 Job Apply"])

# 1. Input Resumes Tab
with tab_resumes:
    st.header("Asset Vault: Input Resumes")
    
    if st.button("🔄 Refresh Asset Vault"):
        st.cache_data.clear()
        st.rerun()

    resumes = list_input_resumes()
    if resumes is not None and len(resumes) > 0:
        df_resumes = pd.DataFrame({"File Path": resumes})
        st.table(df_resumes)
    elif resumes is not None:
        st.info("No resumes found in traceroute-asset-vault/Inputs")

# 2. Historical Applications Tab
with tab_history:
    st.header("Routed History Matrix")
    conn = sqlite3.connect(DB_PATH, timeout=30.0)
    query = "SELECT id, company, position, source_url, status, date_created FROM application_history ORDER BY id DESC"
    df_history = pd.read_sql_query(query, conn)
    conn.close()
    
    if not df_history.empty:
        st.dataframe(df_history, use_container_width=True)
    else:
        st.info("No packets routed yet.")

# 3. Job Apply Tab
with tab_apply:
    st.header("Execute TraceRoute Pipeline")
    
    if "draft_resume" not in st.session_state:
        st.session_state.draft_resume = ""
    if "messages" not in st.session_state:
        st.session_state.messages = []
    if "pipeline_step" not in st.session_state:
        st.session_state.pipeline_step = "input"

    if st.session_state.pipeline_step == "input":
        target_url = st.text_input("Target Job Description URL")
        st.info("The pipeline will automatically search the Vertex AI Datastore for the most relevant resume information.")

        if st.button("Initialize Pipeline", type="primary"):
            with st.spinner("Processing serverless cloud pipeline..."):
                try:
                    # Scrape JD (Asynchronous)
                    async def get_jd_content(url):
                        async with AsyncWebCrawler() as crawler:
                            result = await crawler.arun(url=url)
                            return result.markdown
                    
                    jd_markdown = asyncio.run(get_jd_content(target_url))
                    
                    # Actual LLM Tailoring using Datastore retrieval
                    tailored_text = tailor_resume_with_llm(jd_markdown)
                    
                    st.session_state.draft_resume = tailored_text
                    st.session_state.messages = [{"role": "assistant", "content": "I've analyzed the job description and your resume database. Here is a first draft tailored for this role. How does it look?"}]
                    st.session_state.current_url = target_url
                    st.session_state.pipeline_step = "validate"
                    st.rerun()
                except Exception as e:
                    st.error(f"Pipeline initialization failed: {e}")

    elif st.session_state.pipeline_step == "validate":
        st.subheader("Validate & Refine Draft")
        
        col_chat, col_preview = st.columns([1, 1.2])
        
        with col_chat:
            st.write("💬 Exchange Ideas")
            # Display chat messages from history on app rerun
            for msg in st.session_state.messages:
                st.chat_message(msg["role"]).write(msg["content"])
            
            if prompt := st.chat_input("Suggest changes (e.g., 'Make it more punchy')"):
                st.session_state.messages.append({"role": "user", "content": prompt})
                
                with st.spinner("Consulting executive coach..."):
                    system_instruction = (
                        "You are an expert executive career coach. "
                        "When refining a resume, use the search tool to look up specific details from the user's datastore "
                        "that might better address the feedback. Always ground your changes in actual data from the datastore."
                    )
                    
                    refinement_prompt = f"""
                    Current Draft:
                    {st.session_state.draft_resume}
                    
                    Feedback/Requested Changes:
                    {prompt}
                    
                    Please update the resume to address the feedback. If you need more specific information about the user's background,
                    search the datastore for relevant details that might enhance the resume in the requested way.
                    """
                    tools = []
                    if DATASTORE_ID:
                        retrieval = preview_grounding.Retrieval(
                            source=preview_grounding.VertexAISearch(datastore=DATASTORE_ID)
                        )
                        tools = [Tool.from_retrieval(retrieval)]
                    
                    model = GenerativeModel(
                        DEFAULT_VERTEX_MODEL, 
                        tools=tools, 
                        system_instruction=[system_instruction]
                    )
                    
                    response = model.generate_content(refinement_prompt)
                    st.session_state.draft_resume = response.text
                    st.session_state.messages.append({"role": "assistant", "content": f"I've updated the draft to address: '{prompt}'. See the preview on the right."})
                    st.rerun()

        with col_preview:
            st.write("📄 Live Draft")
            # Allow manual edits to the latest version of the draft
            st.session_state.draft_resume = st.text_area("Manual Polish", value=st.session_state.draft_resume, height=500)
            
            if st.button("Confirm & Generate PDF", type="primary", use_container_width=True):
                st.session_state.final_content = st.session_state.draft_resume
                st.session_state.pipeline_step = "finalize"
                st.rerun()

    elif st.session_state.pipeline_step == "finalize":
        with st.spinner("Generating final assets..."):
            timestamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            conn = sqlite3.connect(DB_PATH, timeout=30.0)
            cursor = conn.cursor()
            cursor.execute(
                "INSERT INTO application_history (source_url, status, date_created) VALUES (?, 'IN_PROGRESS', ?)",
                (st.session_state.current_url, timestamp)
            )
            record_id = cursor.lastrowid
            
            try:
                pdf_filename = f"tailored_resume_{record_id}.pdf"
                output_pdf_path = os.path.join(PDF_DIR, pdf_filename)
                
                # Generate PDF from final content
                generate_pdf_from_text(st.session_state.final_content, output_pdf_path)

                # Upload to GCS
                gcs_path = f"{OUTPUT_RESUMES_PREFIX}{pdf_filename}"
                if upload_to_gcs(output_pdf_path, gcs_path):
                    cursor.execute(
                        "UPDATE application_history SET company='Extracted', position='Tailored', pdf_filename=?, status='COMPLETED' WHERE id=?",
                        (pdf_filename, record_id)
                    )
                    conn.commit()
                    st.success(f"Successfully archived to gs://{GCS_BUCKET_NAME}/{gcs_path}")
                    
                    if st.button("Start New Application"):
                        st.session_state.pipeline_step = "input"
                        st.session_state.draft_resume = ""
                        st.rerun()
                else:
                    st.error("GCS Upload failed.")
            except Exception as e:
                cursor.execute("UPDATE application_history SET status='FAILED' WHERE id=?", (record_id,))
                conn.commit()
                st.error(f"Finalization failed: {e}")
                st.text(traceback.format_exc())
            finally:
                conn.close()

    if st.button("Reset Pipeline"):
        st.session_state.pipeline_step = "input"
        st.session_state.draft_resume = ""
        st.rerun()