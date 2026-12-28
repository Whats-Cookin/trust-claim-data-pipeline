import re

from lib.cleaners import make_subject_uri, normalize_uri
from lib.db import (
    all_claims_generator,
    get_claim,
    get_entity_name,
    get_claim_image,
    get_edge_by_endpoints,
    get_node_by_uri,
    insert_edge,
    insert_node,
    unprocessed_claims_generator,
    update_node_type,
)
from lib.infer import extract_fallback_name, infer_details
from lib.log import failure


def get_or_create_node(node_uri, raw_claim, new_node=None, subject_entity_type_hint=None):
    normalized_uri = normalize_uri(node_uri, raw_claim["issuerId"])
    if normalized_uri is None:
        print(f"ERROR: Failed to normalize a URI of claim {raw_claim.get('id')} - skipping node creation")
        return None
    node_uri = normalized_uri
    existing_node = get_node_by_uri(node_uri)

    # If node exists and we're trying to set it as CLAIM, ensure entType is correct
    if existing_node is not None:
        if new_node and new_node.get('entType') == 'CLAIM' and existing_node.get('entType') != 'CLAIM':
            print(f"Updating existing node {existing_node['id']} from {existing_node.get('entType')} to CLAIM")
            update_node_type(existing_node['id'], 'CLAIM')
            existing_node['entType'] = 'CLAIM'
        return existing_node

    # Node doesn't exist, create it
    if new_node is None:
        # Prefer the name a person actually gave, recorded by the API when the
        # claim was posted; fall back to one derived from the URI.
        name = get_entity_name(node_uri) or extract_fallback_name(node_uri)
        # Use hint if provided, otherwise infer entity type from URI patterns
        if subject_entity_type_hint:
            ent_type = subject_entity_type_hint
            print(f"Using entity type hint: {ent_type}")
        else:
            ent_type = infer_entity_type(node_uri)
        try:
            # Infer details with proper error handling
            details = infer_details(node_uri, save_thumbnail=True)

            thumbnail_uri = ""

            if details:
                (_, thumbnail_uri) = details

            # Create node with inferred or default details
            node = {
                "nodeUri": node_uri,
                "name": name or "Unknown Resource",
                "entType": ent_type,
                "thumbnail": thumbnail_uri,
                "descrip": "",
            }
        except Exception as e:
            print(f"Error inferring details: {failure(e)}")
            # Create a minimal node to prevent future 404 errors
            node = {
                "nodeUri": node_uri,
                "name": name,
                "entType": ent_type,
                "thumbnail": "",
                "descrip": "",
            }
    else:
        node = new_node

        # For CLAIM nodes, try to get image from Image table
        if node.get('entType') == 'CLAIM':
            claim_id = raw_claim.get('id')
            if claim_id and not node.get('image'):
                image_url = get_claim_image(claim_id)
                if image_url:
                    node['image'] = image_url
                    print(f"Set image on the node of claim {claim_id} from Image table")

    # Insert node
    try:
        node["id"] = insert_node(node)
        print(f"Inserted node {node['id']} for claim {raw_claim.get('id')}")
    except Exception as e:
        print(f"Error inserting a node for claim {raw_claim.get('id')}: {failure(e)}")
        # Node object is still returned even if insertion fails

    return node


def get_or_create_edge(start_node, end_node, label, claim_id):
    if start_node is None or end_node is None:
        print(f"ERROR: Cannot create edge for claim {claim_id} - one or both nodes are None")
        return None
    edge = get_edge_by_endpoints(start_node["id"], end_node["id"], claim_id)
    if edge is None:
        edge = {
            "startNodeId": start_node["id"],
            "endNodeId": end_node["id"],
            "label": label,
            "claimId": claim_id,
        }
        edge["id"] = insert_edge(edge)
    # TODO check for consistency with existing edge
    return edge


def make_description(raw_claim):
    descrip = ""
    if raw_claim["score"]:
        descrip += "{} score: {:.2%}".format(
            raw_claim.get("aspect", ""), raw_claim["score"]
        )

    if raw_claim["stars"]:
        descrip += "{} out of 5".format(raw_claim["stars"])

    if raw_claim["statement"]:
        descrip += "\n" + raw_claim["statement"]
    return descrip


def is_uri(string):
    """
    Check if string is a valid URI.
    A valid URI has a scheme followed by a colon and some content.
    Examples: http://..., https://..., did:..., urn:..., mailto:...
    """
    if not string or not isinstance(string, str):
        return False

    # A valid URI must have a scheme (letters, digits, +, -, .) followed by :
    # and then some non-whitespace content
    uri_pattern = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:[^\s]+$")
    return bool(re.match(uri_pattern, string))


def infer_entity_type(uri):
    """
    Infer entity type from URI patterns for subject/object/source nodes.
    CLAIM nodes are handled separately with explicit entType.
    """
    uri_lower = uri.lower()

    # LinkedIn personal profiles
    if 'linkedin.com/in/' in uri_lower:
        return 'PERSON'

    # LinkedIn company pages
    if 'linkedin.com/company/' in uri_lower:
        return 'ORGANIZATION'

    # Twitter/X profiles
    if 'twitter.com/' in uri_lower or 'x.com/' in uri_lower:
        # Exclude common non-profile paths
        if not any(path in uri_lower for path in ['/status/', '/search', '/explore', '/home', '/i/']):
            return 'PERSON'

    # Bluesky profiles
    if 'bsky.app/profile/' in uri_lower or 'bsky.social' in uri_lower:
        return 'PERSON'

    # GitHub profiles (single path segment = user profile)
    if 'github.com/' in uri_lower:
        path = uri_lower.split('github.com/')[-1].strip('/')
        segments = [s for s in path.split('/') if s]
        if len(segments) == 1:
            return 'PERSON'

    # Default to ORGANIZATION for other URIs (websites, domains, etc.)
    return 'ORGANIZATION'


def process_unprocessed():
    for raw_claim in unprocessed_claims_generator():
        process_claim(raw_claim)


def process_all():
    """Process ALL claims, not just new ones. Use for regenerating all nodes/edges."""
    for raw_claim in all_claims_generator():
        process_claim(raw_claim)


def process_targeted(claim_id, subject_entity_type=None):
    # get claim by id
    raw_claim = get_claim(claim_id)
    if raw_claim is None:
        print(f"No public claim {claim_id}")
        return
    process_claim(raw_claim, subject_entity_type)


def process_claim(raw_claim, subject_entity_type=None):
    """
    Process a claim into nodes and edges.

    SPECIAL CASE - SAME_AS claims:
      ONLY creates: [Subject Node] --same_as--> [Object Node]
      No claim node, no subject/object/source edges.
      This enables frontend to merge identity-equivalent nodes.

    ALL OTHER claims:
      [Claim Node] --subject--> [Subject Node]
      [Claim Node] --object--> [Object Node] (if object exists)
      [Claim Node] --source--> [Source Node] (if source exists)

    Args:
        raw_claim: The claim data from the database
        subject_entity_type: Optional hint for subject entity type (PERSON/ORGANIZATION)
    """
    print(f"Processing claim {raw_claim['id']}")

    claim_type = raw_claim.get("claim", "").upper()

    # SPECIAL CASE: SAME_AS claims create ONLY a direct edge between subject and object
    # No claim node, no subject/object/source edges
    if claim_type == "SAME_AS":
        subject_uri = raw_claim["subject"]
        object_uri = raw_claim["object"]

        if not is_uri(subject_uri):
            print(f"Subject is NOT a valid URI, skipping SAME_AS claim {raw_claim['id']}")
            return

        if not object_uri or not is_uri(object_uri):
            print(f"Object is NOT a valid URI, skipping SAME_AS claim {raw_claim['id']}")
            return

        # Create subject and object nodes
        subject_node = get_or_create_node(subject_uri, raw_claim, subject_entity_type_hint=subject_entity_type)
        if subject_node is None:
            print(f"ERROR: Failed to create subject node for SAME_AS claim {raw_claim['id']} - skipping")
            return

        object_node = get_or_create_node(object_uri, raw_claim)
        if object_node is None:
            print(f"ERROR: Failed to create object node for SAME_AS claim {raw_claim['id']} - skipping")
            return

        # Create ONLY the same_as edge - no claim node, no subject/object/source edges
        get_or_create_edge(subject_node, object_node, "same_as", raw_claim["id"])
        print(f"Created same_as edge between nodes {subject_node['id']} and {object_node['id']} (SAME_AS claim {raw_claim['id']})")
        return

    # STANDARD CASE: All other claims become nodes with subject/object/source edges

    # Step 1: Create the claim node
    claim_uri = make_subject_uri(raw_claim)
    claim_node = get_or_create_node(
        claim_uri,
        raw_claim,
        {
            "nodeUri": claim_uri,
            "name": raw_claim["claim"],
            "entType": "CLAIM",
            "descrip": make_description(raw_claim),
            "claimId": raw_claim["id"],  # Link claim node to its source claim
        },
    )
    if claim_node is None:
        print(f"ERROR: Failed to create claim node for claim {raw_claim['id']} - skipping")
        return

    # Step 2: Create subject node and edge: claim --subject--> subject
    subject_uri = raw_claim["subject"]
    if not is_uri(subject_uri):
        print(f"Subject is NOT a valid URI, skipping claim {raw_claim['id']}")
        return

    # Use the hint if provided, otherwise infer from URI
    subject_node = get_or_create_node(subject_uri, raw_claim, subject_entity_type_hint=subject_entity_type)
    if subject_node is None:
        print(f"ERROR: Failed to create subject node for claim {raw_claim['id']} - skipping")
        return

    get_or_create_edge(claim_node, subject_node, "subject", raw_claim["id"])

    # Step 3: Create object node and edge if object exists: claim --object--> object
    object_uri = raw_claim["object"]
    if object_uri:
        object_node = get_or_create_node(object_uri, raw_claim)
        if object_node is None:
            print(f"WARNING: Failed to create object node for claim {raw_claim['id']} - continuing without object")
        else:
            get_or_create_edge(claim_node, object_node, "object", raw_claim["id"])

    # Step 4: Create source node and edge if source exists: claim --source--> source
    source_uri = raw_claim["sourceURI"]
    if source_uri is not None:
        source_node = get_or_create_node(source_uri, raw_claim)
        if source_node is None:
            print(f"WARNING: Failed to create source node for claim {raw_claim['id']} - continuing without source")
        else:
            get_or_create_edge(claim_node, source_node, "source", raw_claim["id"])
