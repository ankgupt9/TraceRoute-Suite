import os
import sys
from google.cloud import discoveryengine_v1beta as discoveryengine
from dotenv import load_dotenv

# Load environment variables from .env
load_dotenv()

def test_datastore_validity():
    """
    Diagnostic tool to verify the Datastore ID and connectivity.
    """
    datastore_id_full = os.getenv("VERTEX_AI_DATASTORE_ID")
    
    if not datastore_id_full:
        print("❌ Error: VERTEX_AI_DATASTORE_ID not found in .env")
        return

    print(f"🔍 Testing Datastore ID: {datastore_id_full}")
    
    # Parse the full resource name
    # Format: projects/{project}/locations/{location}/collections/{collection}/dataStores/{datastore}
    parts = datastore_id_full.split('/')
    if len(parts) != 8:
        print("❌ Error: Invalid format. Expected 8 segments.")
        print("Format: projects/{id}/locations/{loc}/collections/{coll}/dataStores/{ds}")
        return

    project = parts[1]
    location = parts[3]
    
    # Regional locations (like 'us') require a specific API endpoint
    client_options = None
    if location != "global":
        client_options = {"api_endpoint": f"{location}-discoveryengine.googleapis.com"}

    try:
        client = discoveryengine.DataStoreServiceClient(client_options=client_options)
        response = client.get_data_store(name=datastore_id_full)
        
        print(f"✅ Success! Datastore is reachable.")
        print(f"   Display Name: {response.display_name}")
        print(f"   Industry Vertical: {response.industry_vertical.name}")
    except Exception as e:
        print(f"❌ Failure: Could not access datastore.")
        print(f"   Reason: {e}")
        print("\nCommon fixes: Ensure the location ('us' vs 'global') matches your GCP console exactly.")

if __name__ == "__main__":
    test_datastore_validity()