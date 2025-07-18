import re
import json
import PyPDF2
import openpyxl
import csv
from pathlib import Path

def extract_emails(file_path):
    """Extract emails from various file types."""
    email_pattern = r'\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Z|a-z]{2,}\b'
    emails = set()
    
    try:
        file_ext = Path(file_path).suffix.lower()
        
        if file_ext == '.pdf':
            with open(file_path, 'rb') as file:
                reader = PyPDF2.PdfReader(file)
                for page in reader.pages:
                    text = page.extract_text()
                    if text:
                        found_emails = re.findall(email_pattern, text)
                        emails.update(found_emails)
                        
        elif file_ext == '.txt':
            with open(file_path, 'r', encoding='utf-8') as file:
                text = file.read()
                found_emails = re.findall(email_pattern, text)
                emails.update(found_emails)
                
        elif file_ext == '.xlsx':
            workbook = openpyxl.load_workbook(file_path)
            for sheet in workbook.worksheets:
                for row in sheet.iter_rows(values_only=True):
                    for cell in row:
                        if cell and isinstance(cell, str):
                            found_emails = re.findall(email_pattern, cell)
                            emails.update(found_emails)
                            
        elif file_ext == '.csv':
            with open(file_path, 'r', encoding='utf-8') as file:
                reader = csv.reader(file)
                for row in reader:
                    for cell in row:
                        found_emails = re.findall(email_pattern, cell)
                        emails.update(found_emails)
                        
        else:
            print(f"Unsupported file format: {file_ext}")
            
    except Exception as e:
        print(f"Error processing {file_path}: {e}")
    
    return sorted(emails)

def load_existing_emails(json_path):
    """Load existing emails from JSON file if it exists."""
    if Path(json_path).exists():
        with open(json_path, 'r') as file:
            try:
                data = json.load(file)
                return set(data.get('emails', []))
            except json.JSONDecodeError:
                return set()
    return set()

def save_emails_to_json(emails, json_path):
    """Save emails to JSON file."""
    data = {'emails': sorted(emails)}
    with open(json_path, 'w') as file:
        json.dump(data, file, indent=2)

def main():
    # Configuration
    input_file = '.\Start Up mails\Database  Startup Tunisia.csv'  # Change to your file path (with extension)
    json_file = 'emails.json'  # Output JSON file
    
    # Extract emails from file
    new_emails = extract_emails(input_file)
    
    if not new_emails:
        print("No emails found in the file.")
        return
    
    # Load existing emails
    existing_emails = load_existing_emails(json_file)
    
    # Combine old and new emails
    all_emails = existing_emails.union(new_emails)
    
    # Calculate statistics
    new_unique_emails = all_emails - existing_emails
    duplicates = len(new_emails) - len(new_unique_emails)
    
    # Save to JSON
    save_emails_to_json(all_emails, json_file)
    
    # Print report
    print(f"Processing complete!")
    print(f"Total emails in storage: {len(all_emails)}")
    print(f"New emails added: {len(new_unique_emails)}")
    print(f"Duplicate emails found: {duplicates}")
    print(f"Results saved to: {json_file}")

if __name__ == "__main__":
    main()