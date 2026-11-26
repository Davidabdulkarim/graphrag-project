"""Curated fictional enterprise role, skill, technology, and client catalogs."""

from dataclasses import dataclass


@dataclass(frozen=True)
class JobFamily:
    name: str
    titles: tuple[str, ...]
    skills: tuple[str, ...]
    technologies: tuple[str, ...]


@dataclass(frozen=True)
class ProjectDomain:
    name: str
    job_family: str
    focus: str


JOB_FAMILIES = (
    JobFamily("Engineering", ("Software Engineer", "Platform Engineer", "Data Engineer", "QA Engineer"),
              ("Python", "API design", "Data modeling", "Testing", "System design", "Cloud architecture"),
              ("Python", "PostgreSQL", "Docker", "Kubernetes", "Apache Kafka", "GitHub")),
    JobFamily("Data and Analytics", ("Data Analyst", "Analytics Engineer", "Data Scientist", "BI Developer"),
              ("SQL", "Statistical analysis", "Data visualization", "Machine learning", "Data governance"),
              ("SQL", "dbt", "Apache Spark", "Power BI", "Tableau", "Snowflake")),
    JobFamily("Product", ("Product Manager", "Product Owner", "UX Researcher", "Product Designer"),
              ("Product strategy", "User research", "Requirements analysis", "Roadmapping", "Prototyping"),
              ("Jira", "Confluence", "Figma", "Miro", "Azure DevOps")),
    JobFamily("Security", ("Security Engineer", "Security Analyst", "Security Architect", "GRC Specialist"),
              ("Threat modeling", "Incident response", "Identity management", "Risk assessment", "Secure coding"),
              ("Microsoft Sentinel", "Splunk", "Okta", "HashiCorp Vault", "CrowdStrike")),
    JobFamily("Operations", ("Operations Analyst", "Program Manager", "Service Delivery Manager", "Business Analyst"),
              ("Process improvement", "Stakeholder management", "Business analysis", "Change management", "Project planning"),
              ("ServiceNow", "Jira", "Microsoft 365", "Asana", "Salesforce")),
    JobFamily("People", ("People Partner", "Recruiter", "Learning Specialist", "People Analyst"),
              ("Talent acquisition", "Coaching", "Workforce planning", "Learning design", "People analytics"),
              ("Workday", "Greenhouse", "Microsoft 365", "Power BI")),
    JobFamily("Finance", ("Financial Analyst", "Controller", "Finance Business Partner", "Procurement Analyst"),
              ("Financial modeling", "Forecasting", "Accounting", "Procurement", "Internal controls"),
              ("NetSuite", "SAP", "Excel", "Power BI", "Coupa")),
    JobFamily("Sales and Client Success", ("Account Executive", "Client Partner", "Solutions Consultant", "Customer Success Manager"),
              ("Consultative selling", "Negotiation", "Client communication", "Solution design", "Account planning"),
              ("Salesforce", "HubSpot", "Microsoft 365", "Jira", "Zoom")),
)

JOB_TITLES = tuple(dict.fromkeys(
    tuple(title for family in JOB_FAMILIES for title in family.titles)
    + tuple(f"{family.name} Director" for family in JOB_FAMILIES)
    + ("CEO",)
))

PROJECT_DOMAINS = tuple(ProjectDomain(family.name, family.name, focus) for family, focus in zip(
    JOB_FAMILIES,
    ("digital platforms", "trusted analytics", "customer products", "cyber resilience",
     "service transformation", "workforce experience", "financial operations", "client delivery"),
))

DEPARTMENT_NAMES = (
    "Engineering", "Data and Analytics", "Product", "Information Security", "Operations",
    "People and Culture", "Finance", "Client Partnerships", "Research and Development", "Legal",
    "Marketing", "Customer Experience", "Cloud Services", "Enterprise Architecture", "Quality Assurance",
    "Business Transformation", "Corporate Strategy", "Procurement", "Internal Audit", "Communications",
    "Workplace Services", "Application Development", "Data Platforms", "Infrastructure", "Identity Services",
    "Risk and Compliance", "Sales Operations", "Learning and Development", "Design", "Program Management",
    "Analytics Enablement", "Digital Consulting", "Managed Services", "Customer Support", "Innovation",
    "Talent Acquisition", "Financial Planning", "Partner Solutions", "Business Systems", "Technical Support",
    "Governance", "Delivery Excellence", "User Experience", "Automation", "Cloud Operations",
    "Data Governance", "Product Research", "Client Delivery", "Sustainability", "Executive Office",
)

INDUSTRIES = (
    "Financial services", "Healthcare", "Manufacturing", "Retail", "Energy", "Public sector",
    "Telecommunications", "Transportation", "Education", "Media and entertainment", "Insurance",
    "Agriculture", "Professional services", "Logistics", "Technology",
)

OFFICE_LOCATIONS = (
    ("Northstar House", "Stockholm", "Sweden"), ("Harbor Point", "Copenhagen", "Denmark"),
    ("Riverside Works", "Helsinki", "Finland"), ("Summit Plaza", "Oslo", "Norway"),
    ("Cedar Exchange", "Amsterdam", "Netherlands"), ("Meridian Center", "Berlin", "Germany"),
    ("Brightwater Building", "Dublin", "Ireland"), ("Granite Square", "London", "United Kingdom"),
    ("Aurora Campus", "Toronto", "Canada"), ("Cobalt House", "Austin", "United States"),
)

_SKILL_SUFFIXES = ("Foundations", "Applied Practice", "Advanced Practice", "Architecture", "Governance")
_TECHNOLOGY_CATALOG = tuple(dict.fromkeys(
    tech for family in JOB_FAMILIES for tech in family.technologies
)) + (
    "AWS", "Microsoft Azure", "Google Cloud", "Terraform", "Ansible", "Linux", "GitLab",
    "GitHub Actions", "Jenkins", "Redis", "MongoDB", "Elasticsearch", "BigQuery", "Looker",
    "Databricks", "Fivetran", "Airflow", "Dagster", "Apache Flink", "TensorFlow", "PyTorch",
    "scikit-learn", "Jupyter", "LangChain", "FastAPI", "Django", "React", "TypeScript",
    "Node.js", "Java", "Go", "C#", ".NET", "Spring Boot", "GraphQL", "REST", "OpenTelemetry",
    "Prometheus", "Grafana", "Datadog", "PagerDuty", "Nginx", "Istio", "Helm", "Argo CD",
    "Pulumi", "Vault", "Keycloak", "Entra ID", "Okta Workflows", "SAP HANA", "Workday Prism",
    "Oracle Cloud", "Qlik Sense", "MicroStrategy", "Alteryx", "Matillion", "R", "SAS",
    "Amazon Redshift", "Amazon S3", "Amazon EKS", "Azure Functions", "Azure Data Factory",
    "Google Kubernetes Engine", "Cloud Run", "Cloud SQL", "CockroachDB", "MariaDB",
    "Cassandra", "Neo4j", "Amazon Neptune", "JanusGraph", "OpenSearch", "Apache NiFi",
    "Confluent Cloud", "Redpanda", "Debezium", "Trino", "Presto", "Dremio", "Mode Analytics",
    "Metabase", "Apache Superset", "Hex", "Weights & Biases", "MLflow", "Kubeflow", "Ray",
    "Hugging Face Transformers", "ONNX Runtime", "XGBoost", "LightGBM", " spaCy",
    "LangGraph", "LlamaIndex", "Semantic Kernel", "Pandas", "NumPy", "Polars", "DuckDB",
    "Great Expectations", "Soda Core", "Monte Carlo", "Amundsen", "DataHub", "Collibra",
    "Alation", "Immuta", "OneTrust", "Microsoft Purview", "Informatica", "Talend",
    "Boomi", "MuleSoft", "Workato", "Apache Camel", "Kong Gateway", "Apigee", "Postman",
    "Insomnia", "LaunchDarkly", "Unleash", "Sentry", "New Relic", "Honeycomb",
    "Elastic APM", "Fluent Bit", "Loki", "Jaeger", "Consul", "Boundary", "Teleport",
    "Snyk", "Wiz", "Prisma Cloud", "Palo Alto Cortex XDR", "Microsoft Defender for Cloud",
    "Cisco Secure Access", "Zscaler", "Cloudflare", "Akamai", "F5 BIG-IP", "Fortinet FortiGate",
    "Arctic Wolf", "Tenable", "Qualys", "Rapid7", "Veracode", "Checkmarx", "SonarQube",
    "Bitbucket", "Azure Repos", "CircleCI", "Buildkite", "TeamCity", "Octopus Deploy",
    "Flux CD", "Crossplane", "Packer", "Vagrant", "OpenTofu", "AWS CDK", "Bicep",
    "Microsoft Teams", "Slack", "Zoom Phone", "Google Workspace", "SharePoint Online",
    "Box", "DocuSign", "Adobe Experience Cloud", "Zendesk", "Freshservice", "Intercom",
    "Pendo", "Amplitude", "Mixpanel", "Optimizely", "Contentful", "Sanity", "Shopify",
    "Stripe", "Adyen", "Temenos", "Guidewire", "Duck Creek", "Epic Systems", "Cerner",
    "Veeva Vault", "Siemens Teamcenter", "PTC Windchill", "Dassault 3DEXPERIENCE",
    "Esri ArcGIS", "Autodesk Construction Cloud", "Blue Yonder", "Manhattan Active",
)


def skill_catalog() -> tuple[tuple[str, str], ...]:
    """Return stable (skill name, category) records from curated role vocabularies."""
    base: dict[str, str] = {}
    for family in JOB_FAMILIES:
        for skill in family.skills:
            base.setdefault(skill, family.name)
    expanded = [(name, category) for name, category in base.items()]
    for family in JOB_FAMILIES:
        for skill in family.skills:
            for suffix in _SKILL_SUFFIXES:
                label = f"{skill} {suffix}"
                if label not in base:
                    base[label] = family.name
                    expanded.append((label, family.name))
    return tuple(expanded)


def technology_catalog() -> tuple[tuple[str, str], ...]:
    """Return stable technology names with curated functional categories."""
    categories = {tech: family.name for family in JOB_FAMILIES for tech in family.technologies}
    return tuple((name.strip(), categories.get(name.strip(), "Technology Platforms")) for name in dict.fromkeys(_TECHNOLOGY_CATALOG))
