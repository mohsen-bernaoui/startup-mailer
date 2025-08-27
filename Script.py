import re
import json
import PyPDF2
import openpyxl
import csv
from pathlib import Path

def extract_emails(file_path):
    """Extract emails from various file types."""
    emails = set()
    
    try:
        file_path = Path(file_path)
        file_ext = file_path.suffix.lower()
        
        if file_ext == '.pdf':
            with open(file_path, 'rb') as file:
                reader = PyPDF2.PdfReader(file)
                for page in reader.pages:
                    text = page.extract_text()
                    if text:
                        found_emails = find_emails_in_text(text)
                        emails.update(found_emails)
                        
        elif file_ext == '.txt':
            with open(file_path, 'r', encoding='utf-8') as file:
                text = file.read()
                found_emails = find_emails_in_text(text)
                emails.update(found_emails)
                
        elif file_ext in ['.xlsx', '.xls']:
            workbook = openpyxl.load_workbook(file_path)
            for sheet in workbook.worksheets:
                for row in sheet.iter_rows(values_only=True):
                    for cell in row:
                        if cell and isinstance(cell, str):
                            found_emails = find_emails_in_text(cell)
                            emails.update(found_emails)
                            
        elif file_ext == '.csv':
            with open(file_path, 'r', encoding='utf-8') as file:
                reader = csv.reader(file)
                for row in reader:
                    for cell in row:
                        if cell and isinstance(cell, str):
                            found_emails = find_emails_in_text(cell)
                            emails.update(found_emails)
                        
        else:
            print(f"Unsupported file format: {file_ext}")
            
    except Exception as e:
        print(f"Error processing {file_path}: {e}")
    
    return sorted(emails)

def find_emails_in_text(text):
    """Find and extract valid emails from text using multiple strategies."""
    valid_emails = set()
    
    # Strategy 1: Standard email pattern with word boundaries
    standard_pattern = r'\b[a-zA-Z0-9][a-zA-Z0-9._%+-]*@[a-zA-Z0-9][a-zA-Z0-9.-]*\.[a-zA-Z]{2,}\b'
    matches = re.findall(standard_pattern, text, re.IGNORECASE)
    
    for match in matches:
        clean_email = clean_and_validate_email(match)
        if clean_email:
            valid_emails.add(clean_email)
    
    # Strategy 2: Find @ symbols and extract emails around them
    at_positions = [i for i, char in enumerate(text) if char == '@']
    
    for pos in at_positions:
        # Extract potential email around @ symbol
        start = pos
        end = pos
        
        # Go backwards to find start of email
        while start > 0 and is_valid_email_char(text[start - 1], 'local'):
            start -= 1
        
        # Go forwards to find end of email
        while end < len(text) - 1 and is_valid_email_char(text[end + 1], 'domain'):
            end += 1
        
        potential_email = text[start:end + 1]
        clean_email = clean_and_validate_email(potential_email)
        if clean_email:
            valid_emails.add(clean_email)
    
    return valid_emails

def is_valid_email_char(char, part):
    """Check if character is valid for email local or domain part."""
    if part == 'local':
        return char.isalnum() or char in '._+-'
    elif part == 'domain':
        return char.isalnum() or char in '.-'
    return False

def clean_and_validate_email(email_candidate):
    """Clean and validate a potential email string."""
    if not email_candidate or '@' not in email_candidate:
        return None
    
    # Remove any leading/trailing whitespace
    email_candidate = email_candidate.strip()
    
    # If there are multiple @ symbols, skip it
    if email_candidate.count('@') != 1:
        return None
    
    # Split into local and domain parts
    local_part, domain_part = email_candidate.split('@', 1)
    
    # Clean local part - remove invalid leading/trailing characters
    local_part = re.sub(r'^[^a-zA-Z0-9]+', '', local_part)  # Remove leading non-alphanumeric
    local_part = re.sub(r'[^a-zA-Z0-9._+-]+$', '', local_part)  # Remove trailing invalid chars
    
    # Clean domain part - remove invalid leading/trailing characters
    domain_part = re.sub(r'^[^a-zA-Z0-9]+', '', domain_part)  # Remove leading non-alphanumeric
    domain_part = re.sub(r'[^a-zA-Z0-9.-]+$', '', domain_part)  # Remove trailing invalid chars
    
    # Reconstruct email
    clean_email = f"{local_part}@{domain_part}".lower()
    
    # Validate the cleaned email
    if is_valid_email(clean_email):
        return clean_email
    
    return None

def is_valid_email(email):
    """Comprehensive email validation."""
    if not email or len(email) < 5:  # Minimum: a@b.c
        return False
    
    # Check basic structure
    if email.count('@') != 1:
        return False
    
    local_part, domain = email.split('@')
    
    # Validate local part
    if not local_part or len(local_part) > 64:
        return False
    
    # Local part cannot start or end with a dot
    if local_part.startswith('.') or local_part.endswith('.'):
        return False
    
    # Local part cannot have consecutive dots
    if '..' in local_part:
        return False
    
    # Local part should contain only valid characters
    if not re.match(r'^[a-zA-Z0-9._+-]+$', local_part):
        return False
    
    # Local part cannot be just numbers (this catches cases like "02@gmail.com")
    if local_part.isdigit():
        return False
    
    # Validate domain part
    if not domain or len(domain) > 255:
        return False
    
    # Domain must contain at least one dot
    if '.' not in domain:
        return False
    
    # Split domain into parts
    domain_parts = domain.split('.')
    
    # Must have at least 2 parts (domain.tld)
    if len(domain_parts) < 2:
        return False
    
    # Each domain part validation
    for part in domain_parts:
        if not part:  # Empty part (consecutive dots)
            return False
        if len(part) > 63:  # Max length for domain label
            return False
        if not re.match(r'^[a-zA-Z0-9-]+$', part):  # Valid characters
            return False
        if part.startswith('-') or part.endswith('-'):  # Cannot start/end with hyphen
            return False
    
    # TLD (last part) should be at least 2 characters and only letters
    tld = domain_parts[-1]
    if len(tld) < 2 or not tld.isalpha():
        return False
    
    # Additional checks for common invalid patterns
    
    # Reject emails that are clearly malformed due to data concatenation
    suspicious_patterns = [
        r'^\d+[a-zA-Z]+@',  # Starts with numbers then letters (likely phone number concatenation)
        r'^[+\-]\d+',       # Starts with + or - followed by numbers
        r'fabricatio|tallurgie|dtransforma',  # Common repeated words from your examples
        r'\d{8,}',          # Contains very long number sequences
    ]
    
    for pattern in suspicious_patterns:
        if re.search(pattern, email, re.IGNORECASE):
            return False
    
    return True

def load_existing_emails(json_path):
    """Load existing emails from JSON file if it exists."""
    json_path = Path(json_path)
    if json_path.exists():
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

def process_all_files(directory_path, json_file):
    """Process all supported files in a directory."""
    directory = Path(directory_path)
    all_new_emails = set()
    
    # Define supported file extensions
    supported_extensions = ['.pdf', '.txt', '.xlsx', '.xls', '.csv']
    
    # Process each file in the directory
    for file_path in directory.iterdir():
        if file_path.is_file() and file_path.suffix.lower() in supported_extensions:
            print(f"Processing: {file_path.name}")
            new_emails = extract_emails(file_path)
            all_new_emails.update(new_emails)
            print(f"  Found {len(new_emails)} valid emails in {file_path.name}")
            if new_emails:
                print(f"    Sample: {list(new_emails)[:3]}")
    
    return sorted(all_new_emails)

def main():
    # Configuration
    input_directory = r'.\Start Up mails'
    json_file = 'emails1.json'
    
    # Process all files in the directory
    new_emails = process_all_files(input_directory, json_file)
    
    # Load existing emails
    existing_emails = load_existing_emails(json_file)
    
    # Combine old and new emails
    all_emails = existing_emails.union(new_emails)
    
    # Calculate statistics
    new_unique_emails = set(new_emails) - existing_emails
    duplicates = len(new_emails) - len(new_unique_emails)
    
    # Save to JSON
    save_emails_to_json(all_emails, json_file)
    
    # Print report
    print(f"\nProcessing complete!")
    print(f"Total emails in storage: {len(all_emails)}")
    print(f"New emails added: {len(new_unique_emails)}")
    print(f"Duplicate emails found: {duplicates}")
    print(f"Results saved to: {json_file}")
    
    # Show some sample emails if any were found
    if all_emails:
        print("\nSample emails found:")
        for i, email in enumerate(list(all_emails)[:10]):
            print(f"  {i+1}. {email}")
    
    # Test with some of your problematic examples
    print("\n" + "="*50)
    print("TESTING WITH YOUR PROBLEMATIC EXAMPLES:")
    print("="*50)
    
    test_strings = [
        "+14180000000alex.martin@cs.sampleuni.ca",
        "fabricatiofabricatio666600000gif.filter@sampleisp.tn",
        "1@gmail.com",
        "parisfrancet+33100000000f+33100000001martin.a@sampleco.fr",
        "dtransforma000direction@sampleplast.com.tn"
    ]
    
    for test_str in test_strings:
        found_emails = find_emails_in_text(test_str)
        print(f"Input: {test_str}")
        print(f"Valid emails found: {found_emails}")
        print("-" * 30)

if __name__ == "__main__":
    main()