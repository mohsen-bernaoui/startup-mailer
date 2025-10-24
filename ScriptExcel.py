import pandas as pd
from io import StringIO

def create_excel_from_data():
    # Your data as a string
    data = """Sprint,Sprint Name,Priority,Duration,Weeks,Total Hours,Story,Story Name,Task,Task Hours,Task Details,Story Total,Sprint Total
1,Core Campaign Management,HIGH,2-3 weeks,2.5,80,1,Create and manage email campaigns,Create Campaign Creation Form,8,"Frontend: Multi-section form, real-time validation, delivery settings, schedule picker. Backend: API endpoint, schedule validation, permission verification",26,80
1,Core Campaign Management,HIGH,2-3 weeks,2.5,80,1,Create and manage email campaigns,Implement Campaign CRUD API,6,"API Endpoints: Create, read, update, delete operations. Business Logic: Status transitions, ownership verification, soft delete",26,80
1,Core Campaign Management,HIGH,2-3 weeks,2.5,80,1,Create and manage email campaigns,Build Campaign Dashboard UI,8,"Components: List view, status badges, search/filter, bulk actions. UX: Real-time updates, quick actions, mobile-responsive",26,80
1,Core Campaign Management,HIGH,2-3 weeks,2.5,80,1,Create and manage email campaigns,Campaign Status Management,4,"Workflow: Status transitions, business rules, change logging. Validation: Activation requirements, pause/resume conditions",26,80
1,Core Campaign Management,HIGH,2-3 weeks,2.5,80,2,Upload and manage email lists,CSV/Excel Upload Component,8,"Frontend: Drag-drop interface, file validation, progress indicators. Backend: File parsing, chunked processing, temporary storage",26,80
1,Core Campaign Management,HIGH,2-3 weeks,2.5,80,2,Upload and manage email lists,Email Validation Service,6,"Validation: Format checking, domain verification, duplicate detection. Processing: Batch validation, error reporting, statistics",26,80
1,Core Campaign Management,HIGH,2-3 weeks,2.5,80,2,Upload and manage email lists,Email List Management UI,8,"Interface: Paginated display, advanced filtering, bulk operations. Features: Search, status filtering, real-time statistics",26,80
1,Core Campaign Management,HIGH,2-3 weeks,2.5,80,2,Upload and manage email lists,Connect Emails to Campaigns,4,"Database: Relationships, indexes, cascade rules. Business Logic: Counting, capacity limits, ownership",26,80
1,Core Campaign Management,HIGH,2-3 weeks,2.5,80,3,Design email templates,WYSIWYG Email Editor,12,"Features: Rich text editing, variable insertion, real-time preview. Technical: HTML sanitization, CSS inlining, auto-save",28,80
1,Core Campaign Management,HIGH,2-3 weeks,2.5,80,3,Design email templates,Template Management System,6,"Organization: Categorization, version history, default templates. Management: Duplication, search, usage tracking",28,80
1,Core Campaign Management,HIGH,2-3 weeks,2.5,80,3,Design email templates,Template Variables System,6,"Types: User personalization, campaign-specific, system variables. Engine: Substitution logic, conditional content, validation",28,80
1,Core Campaign Management,HIGH,2-3 weeks,2.5,80,3,Design email templates,Save/Load Template Functionality,4,"Persistence: Auto-save, version control, export/import. UX: Template preview, quick selection, organization",28,80
2,Email Sending Engine,HIGH,2 weeks,2,68,4,Send emails reliably,Email Service Integration,6,"Provider: Multiple provider support, failover strategies. Preparation: Header optimization, tracking pixels, encoding",24,68
2,Email Sending Engine,HIGH,2 weeks,2,68,4,Send emails reliably,Redis Queue System,8,"Architecture: Job queues, priority system, rate limiting. Processing: Concurrent sending, retry mechanisms, monitoring",24,68
2,Email Sending Engine,HIGH,2 weeks,2,68,4,Send emails reliably,Retry Logic for Failed Emails,6,"Strategy: Exponential backoff, retry conditions, failure handling. Classification: Error mapping, timeout handling, resource limits",24,68
2,Email Sending Engine,HIGH,2 weeks,2,68,4,Send emails reliably,Rate Limiting Per Client,4,"Strategy: Per-client limits, time-based quotas, burst capacity. Enforcement: Real-time tracking, graceful handling, notifications",24,68
2,Email Sending Engine,HIGH,2 weeks,2,68,5,Schedule campaigns,Scheduling Interface with Calendar,8,"Interface: Calendar-based scheduling, recurring schedules. UX: Conflict detection, timezone management, quick templates",20,68
2,Email Sending Engine,HIGH,2 weeks,2,68,5,Schedule campaigns,Cron Jobs for Scheduled Sending,6,"Engine: Campaign activation, time-based pausing, maintenance. Execution: Batch processing, error handling, logging",20,68
2,Email Sending Engine,HIGH,2 weeks,2,68,5,Schedule campaigns,Timezone Support,4,"Management: Detection, UTC conversion, daylight saving. Interface: Selection dropdowns, local time display",20,68
2,Email Sending Engine,HIGH,2 weeks,2,68,5,Schedule campaigns,Send Now Functionality,2,"Immediate: Bypass schedule, queue prioritization. Validation: Readiness checking, permission verification",20,68
2,Email Sending Engine,HIGH,2 weeks,2,68,6,Track email delivery,Email Tracking Pixels,6,"Implementation: Pixel generation, open tracking, image serving. Analytics: Open timing, device detection, geographic data",24,68
2,Email Sending Engine,HIGH,2 weeks,2,68,6,Track email delivery,Webhook System for Email Events,6,"Integration: Provider webhooks, event processing, real-time updates. Processing: Event validation, duplicate detection, error handling",24,68
2,Email Sending Engine,HIGH,2 weeks,2,68,6,Track email delivery,Real-time Email Tracking,8,"Metrics: Opens, clicks, bounces, unsubscribes. Processing: Real-time aggregation, status updates, alerting",24,68
2,Email Sending Engine,HIGH,2 weeks,2,68,6,Track email delivery,Automatic Status Updates,4,"Updates: Automatic status changes, completion detection. Business Rules: Campaign completion, performance thresholds",24,68
3,Analytics & Reporting,MEDIUM,1.5 weeks,1.5,44,7,View campaign analytics,Analytics Dashboard UI,8,"Components: Overview metrics, performance charts, real-time stats. Visualization: Trend analysis, comparative views, geographic maps",24,44
3,Analytics & Reporting,MEDIUM,1.5 weeks,1.5,44,7,View campaign analytics,Performance Metrics Calculation,6,"Metrics: Delivery rates, engagement rates, bounce rates. Processing: Rolling averages, benchmarking, trend analysis",24,44
3,Analytics & Reporting,MEDIUM,1.5 weeks,1.5,44,7,View campaign analytics,Data Visualization Implementation,6,"Charts: Time-series, bar charts, heat maps, pie charts. Features: Date range selection, filtering, tooltips",24,44
3,Analytics & Reporting,MEDIUM,1.5 weeks,1.5,44,7,View campaign analytics,Export Functionality,4,"Formats: CSV, PDF, Excel, scheduled reports. Features: Custom columns, filter preservation, branding",24,44
3,Analytics & Reporting,MEDIUM,1.5 weeks,1.5,44,8,Track email engagement,Click Tracking System,6,"Implementation: Unique link generation, event capture, redirection. Analytics: Heat maps, click patterns, timing analysis",20,44
3,Analytics & Reporting,MEDIUM,1.5 weeks,1.5,44,8,Track email engagement,Engagement Scoring,4,"Algorithm: Multi-factor scoring, weighted activities, trends. Factors: Open frequency, click behavior, conversions",20,44
3,Analytics & Reporting,MEDIUM,1.5 weeks,1.5,44,8,Track email engagement,Geographic Analytics,6,"Tracking: IP-based detection, regional analysis, timezone patterns. Visualization: Interactive maps, regional comparisons",20,44
3,Analytics & Reporting,MEDIUM,1.5 weeks,1.5,44,8,Track email engagement,Device & Client Analytics,4,"Analytics: Client detection, device analysis, rendering issues. Reporting: Performance by client, optimization recommendations",20,44
4,Security & User Management,MEDIUM,1.5 weeks,1.5,44,9,Manage email preferences,Unsubscribe Management,4,"Compliance: One-click unsubscribe, reason capture, legal verification. Management: List management, re-subscription, suppression",20,44
4,Security & User Management,MEDIUM,1.5 weeks,1.5,44,9,Manage email preferences,Preference Center,6,"Management: Frequency settings, content categories, opt-ins. UX: Easy updates, confirmation, change history",20,44
4,Security & User Management,MEDIUM,1.5 weeks,1.5,44,9,Manage email preferences,Suppression Lists,4,"Management: Global/client lists, bounce handling, manual management. Integration: Real-time checking, import/export, synchronization",20,44
4,Security & User Management,MEDIUM,1.5 weeks,1.5,44,9,Manage email preferences,GDPR Compliance,6,"Compliance: Data access requests, right to be forgotten, consent tracking. Tools: Compliance reporting, audit trails, data export",20,44
4,Security & User Management,MEDIUM,1.5 weeks,1.5,44,10,Manage system users,Admin Dashboard,8,"Interface: System overview, user management, performance monitoring. Features: Activity monitoring, usage statistics, alert center",24,44
4,Security & User Management,MEDIUM,1.5 weeks,1.5,44,10,Manage system users,User Management CRUD,6,"Operations: User creation, profile management, role assignment. Security: Permission verification, session monitoring, logging",24,44
4,Security & User Management,MEDIUM,1.5 weeks,1.5,44,10,Manage system users,System Monitoring,6,"Monitoring: Performance metrics, error tracking, resource usage. Alerting: Threshold-based alerts, notification routing, escalation",24,44
4,Security & User Management,MEDIUM,1.5 weeks,1.5,44,10,Manage system users,Audit Logging,4,"Framework: Activity logging, security events, data changes. Management: Search/filter, retention policies, export capabilities",24,44
5,Enhanced Security,MEDIUM,1 week,1,22,11,Enhanced security features,Two-Factor Authentication,8,"Implementation: TOTP-based, backup codes, recovery process. UX: Simple setup, QR codes, remember device",22,22
5,Enhanced Security,MEDIUM,1 week,1,22,11,Enhanced security features,Session Management,4,"Security: Secure handling, automatic timeout, concurrent sessions. Controls: Session termination, device management, activity detection",22,22
5,Enhanced Security,MEDIUM,1 week,1,22,11,Enhanced security features,Role-Based Permissions,6,"System: Granular permissions, role hierarchy, inheritance. Interface: Visual management, role assignment, access auditing",22,22
5,Enhanced Security,MEDIUM,1 week,1,22,11,Enhanced security features,API Rate Limiting,4,"Protection: Per-user limits, burst management, usage monitoring. Developer: Documentation, status reporting, key management",22,22
6,Performance & Scale,LOW,1.5 weeks,1.5,44,12,Fast and responsive application,Caching Implementation,6,"Strategy: Redis caching, query caching, asset caching. Optimization: Cache warming, distributed management, monitoring",22,44
6,Performance & Scale,LOW,1.5 weeks,1.5,44,12,Fast and responsive application,Database Optimization,6,"Tuning: Query optimization, indexing, connection pooling. Monitoring: Performance tracking, index analysis, maintenance",22,44
6,Performance & Scale,LOW,1.5 weeks,1.5,44,12,Fast and responsive application,Frontend Performance,4,"Techniques: Code splitting, asset compression, image optimization. UX: Loading states, progressive rendering, performance tracking",22,44
6,Performance & Scale,LOW,1.5 weeks,1.5,44,12,Fast and responsive application,Background Processing,6,"Operations: Async processing, batch optimization, progress tracking. Architecture: Worker management, job priorities, resource handling",22,44
6,Performance & Scale,LOW,1.5 weeks,1.5,44,13,Handle large email volumes,Bulk Operations,6,"Processing: Batch operations, memory efficiency, progress tracking. Features: Chunked processing, parallel operations, cancellation",22,44
6,Performance & Scale,LOW,1.5 weeks,1.5,44,13,Handle large email volumes,Scalability Architecture,6,"Planning: Horizontal scaling, load balancing, database sharding. Infrastructure: Auto-scaling, resource provisioning, testing",22,44
6,Performance & Scale,LOW,1.5 weeks,1.5,44,13,Handle large email volumes,Monitoring & Alerting,4,"Stack: Performance monitoring, infrastructure tracking, metrics. Dashboard: Real-time status, historical trends, capacity forecasting",22,44
6,Performance & Scale,LOW,1.5 weeks,1.5,44,13,Handle large email volumes,Optimization & Tuning,6,"Tuning: Application profiling, bottleneck identification, configuration. Improvement: Testing automation, benchmarking, regression detection",22,44"""
    
    # Convert string data to DataFrame
    df = pd.read_csv(StringIO(data))
    
    # Create Excel file
    filename = "sprint_planning.xlsx"
    
    # Create Excel writer object
    with pd.ExcelWriter(filename, engine='openpyxl') as writer:
        # Write main data sheet
        df.to_excel(writer, sheet_name='Sprint Planning', index=False)
        
        # Auto-adjust column widths
        worksheet = writer.sheets['Sprint Planning']
        for column in worksheet.columns:
            max_length = 0
            column_letter = column[0].column_letter
            for cell in column:
                try:
                    if len(str(cell.value)) > max_length:
                        max_length = len(str(cell.value))
                except:
                    pass
            adjusted_width = (max_length + 2)
            worksheet.column_dimensions[column_letter].width = adjusted_width
    
    print(f"Excel file '{filename}' created successfully!")
    print(f"Total rows: {len(df)}")
    print(f"Total sprints: {df['Sprint'].nunique()}")
    print(f"Total stories: {df['Story'].nunique()}")
    print(f"Total tasks: {len(df)}")

# Alternative function if you want to load from a CSV file
def create_excel_from_csv(csv_file_path):
    """
    Use this function if you have the data in a CSV file
    """
    df = pd.read_csv(csv_file_path)
    
    filename = "sprint_planning_from_csv.xlsx"
    df.to_excel(filename, index=False, sheet_name='Sprint Planning')
    print(f"Excel file '{filename}' created from CSV!")

if __name__ == "__main__":
    # Create Excel file from the embedded data
    create_excel_from_data()
    
    # If you have a CSV file, uncomment the line below and provide the file path
    # create_excel_from_csv('your_file.csv')