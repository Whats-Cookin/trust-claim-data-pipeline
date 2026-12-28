import psycopg2
from psycopg2.pool import ThreadedConnectionPool
from contextlib import contextmanager
try:
    from flask import g, current_app
    FLASK_AVAILABLE = True
except ImportError:
    FLASK_AVAILABLE = False

from lib.config import DB_HOST, DB_NAME, DB_PASSWORD, DB_PORT, DB_USER

# A private claim has no words and no names in the graph, and never goes out on a network
# (trust_claim_backend src/lib/exposure.ts). Everything here reads claims through these two.
PUBLIC_CLAIMS = """(SELECT * FROM "Claim" WHERE exposure = 'PUBLIC') AS public_claims"""
# To send out: nor does a public claim that says the address of a private node.
PUBLISHABLE_CLAIMS = """(
    SELECT * FROM "Claim" c WHERE exposure = 'PUBLIC' AND NOT EXISTS (
        SELECT 1 FROM "Node" n WHERE n.exposure <> 'PUBLIC'
        AND n."nodeUri" IN (c.subject, c.object, c."sourceURI", c."issuerId")
    )
) AS publishable_claims"""

# Global pool for non-Flask contexts (like cron jobs)
_global_pool = None

def get_pool():
    """Get or create the connection pool for both Flask and non-Flask contexts"""
    global _global_pool
    
    if FLASK_AVAILABLE and current_app:
        # If we're in a Flask context, use g
        from flask import g
        if not hasattr(g, 'db_pool'):
            g.db_pool = ThreadedConnectionPool(
                minconn=1,
                maxconn=10,
                database=DB_NAME,
                user=DB_USER,
                password=DB_PASSWORD,
                host=DB_HOST,
                port=DB_PORT
            )
        return g.db_pool
    else:
        # We're not in a Flask context (e.g., cron job)
        if _global_pool is None:
            _global_pool = ThreadedConnectionPool(
                minconn=1,
                maxconn=10,
                database=DB_NAME,
                user=DB_USER,
                password=DB_PASSWORD,
                host=DB_HOST,
                port=DB_PORT
            )
        return _global_pool

def cleanup():
    """Cleanup function for non-Flask contexts"""
    global _global_pool
    if _global_pool is not None:
        _global_pool.closeall()
        _global_pool = None

def init_app(app):
    """Initialize the Flask application with database handling"""
    def close_pool(e=None):
        from flask import g
        pool = getattr(g, 'db_pool', None)
        if pool is not None:
            pool.closeall()
            g.pop('db_pool', None)
            
    app.teardown_appcontext(close_pool)

@contextmanager
def get_db_connection():
    """Context manager for database connections"""
    pool = get_pool()
    conn = pool.getconn()
    try:
        yield conn
    finally:
        if not conn.closed:
            conn.commit()  # Ensure any pending transaction is committed
            pool.putconn(conn)

@contextmanager
def get_db_cursor():
    """Context manager for database cursors"""
    with get_db_connection() as conn:
        with conn.cursor() as cursor:
            yield cursor

def get_claim(claim_id):
    with get_db_cursor() as cur:
        cur.execute(
            'SELECT id, subject, claim, object, statement, "effectiveDate", "sourceURI", "howKnown", "dateObserved", "digestMultibase", author, curator, aspect, score, stars, amt, unit, "howMeasured", "intendedAudience", "respondAt", confidence, "issuerId", "issuerIdType", "claimAddress", proof FROM ' + PUBLIC_CLAIMS + ' WHERE id = %s',
            (claim_id,)
        )
        columns = [desc[0] for desc in cur.description]
        row = cur.fetchone()
        return dict(zip(columns, row)) if row else None

def unprocessed_claims_generator():
    with get_db_cursor() as cur:
        # find latest processed claim (a private claim never gets an edge, so its number is not among these)
        QUERY_LATEST_CLAIMID = 'SELECT MAX("claimId") FROM "Edge"'
        cur.execute(QUERY_LATEST_CLAIMID)
        latest_claimid = cur.fetchone()[0] or 0

        # Read data from the Claim model
        cur.execute(
            'SELECT id, subject, claim, object, statement, "effectiveDate", "sourceURI", "howKnown", "dateObserved", "digestMultibase", author, curator, aspect, score, stars, amt, unit, "howMeasured", "intendedAudience", "respondAt", confidence, "issuerId", "issuerIdType", "claimAddress", proof FROM ' + PUBLIC_CLAIMS + ' WHERE id > %s',
            (latest_claimid,)
        )

        columns = [desc[0] for desc in cur.description]
        while True:
            rows = cur.fetchmany(1000)  # Fetch in batches of 1000
            if not rows:
                break
            for row in rows:
                yield dict(zip(columns, row))

def all_claims_generator():
    """Generator that yields ALL claims for reprocessing."""
    with get_db_cursor() as cur:
        cur.execute(
            'SELECT id, subject, claim, object, statement, "effectiveDate", "sourceURI", "howKnown", "dateObserved", "digestMultibase", author, curator, aspect, score, stars, amt, unit, "howMeasured", "intendedAudience", "respondAt", confidence, "issuerId", "issuerIdType", "claimAddress", proof FROM ' + PUBLIC_CLAIMS + ' ORDER BY id'
        )

        columns = [desc[0] for desc in cur.description]
        while True:
            rows = cur.fetchmany(1000)  # Fetch in batches of 1000
            if not rows:
                break
            for row in rows:
                yield dict(zip(columns, row))

def unpublished_claims_generator():
    with get_db_cursor() as cur:
        cur.execute(
            'SELECT id, subject, claim, object, statement, "effectiveDate", "sourceURI", "howKnown", "dateObserved", "digestMultibase", author, curator, aspect, score, stars, amt, unit, "howMeasured", "intendedAudience", "respondAt", confidence, "issuerId", "issuerIdType", "claimAddress", proof FROM ' + PUBLISHABLE_CLAIMS + ' WHERE "claimAddress" is NULL or "claimAddress" = \'\''
        )
        columns = [desc[0] for desc in cur.description]
        while True:
            rows = cur.fetchmany(1000)  # Fetch in batches of 1000
            if not rows:
                break
            for row in rows:
                yield dict(zip(columns, row))

def execute_sql_query(query, params=None):
    with get_db_cursor() as cur:
        cur.execute(query, params)
        result = cur.fetchone()
        if result is not None:
            col_names = [desc[0] for desc in cur.description]
            return dict(zip(col_names, result))
        return None

def update_claim_address(claim_id, claim_address):
    """Update the claimAddress field of a claim"""
    if not claim_id:
        raise Exception("Cannot update without a claim id")
    with get_db_cursor() as cur:
        cur.execute(
            'UPDATE "Claim" SET "claimAddress" = %s WHERE id = %s',
            (claim_address, claim_id)
        )

def insert_data(table, data):
    quoted_keys = ['"' + key + '"' for key in data.keys()]
    query = f'INSERT INTO "{table}" ({", ".join(quoted_keys)}) VALUES ({", ".join(["%s"]*len(data))}) RETURNING id;'
    result = execute_sql_query(query, tuple(data.values()))
    return result['id'] if result else None

def insert_node(node):
    """Insert a Node into the database using INSERT ON CONFLICT to prevent duplicates.

    If a node with the same nodeUri already exists:
    - If the existing node has no image and the new node has an image, update it
    - Otherwise, return the existing node's ID
    """
    quoted_keys = ['"' + key + '"' for key in node.keys()]
    placeholders = ["%s"] * len(node)

    # Build the INSERT ... ON CONFLICT query
    query = f'''
        INSERT INTO "Node" ({", ".join(quoted_keys)})
        VALUES ({", ".join(placeholders)})
        ON CONFLICT ("nodeUri") DO UPDATE SET
            image = CASE
                WHEN ("Node".image IS NULL OR "Node".image = '') AND EXCLUDED.image IS NOT NULL
                THEN EXCLUDED.image
                ELSE "Node".image
            END,
            thumbnail = CASE
                WHEN ("Node".thumbnail IS NULL OR "Node".thumbnail = '') AND EXCLUDED.thumbnail IS NOT NULL
                THEN EXCLUDED.thumbnail
                ELSE "Node".thumbnail
            END
        RETURNING id;
    '''

    result = execute_sql_query(query, tuple(node.values()))
    return result['id'] if result else None


def get_entity_name(uri):
    """The name the API recorded for this URI, if a person supplied one.

    uri_entities is written when a claim is posted and carries the name the
    person signing gave. This pipeline runs afterwards and would otherwise name
    the node from the URL slug, so a LinkedIn profile becomes
    "Mahmoud Jameel 425833144" instead of Mahmoud Jameel. A name a person gave
    wins over one derived from the URI.
    """
    query = 'SELECT name FROM uri_entities WHERE uri = %s;'
    try:
        row = execute_sql_query(query, (uri,))
    except Exception as e:
        print("Could not read uri_entities for {}: {}".format(uri, e))
        return None
    if not row:
        return None
    name = (row['name'] or '').strip()
    return name or None


def update_node_type(node_id, ent_type):
    """Update the entType of an existing node."""
    query = '''
        UPDATE "Node"
        SET "entType" = %s
        WHERE id = %s
    '''
    execute_sql_query(query, (ent_type, node_id))


def insert_edge(edge):
    """Insert an Edge into the database using INSERT ON CONFLICT to prevent duplicates.

    New model: Each claim can only have ONE edge of each label type (subject/object/source).
    If an edge with the same startNodeId, label, claimId already exists,
    return the existing edge's ID.
    """
    quoted_keys = ['"' + key + '"' for key in edge.keys()]
    placeholders = ["%s"] * len(edge)

    query = f'''
        INSERT INTO "Edge" ({', '.join(quoted_keys)})
        VALUES ({', '.join(placeholders)})
        ON CONFLICT ("startNodeId", label, "claimId") DO NOTHING
        RETURNING id;
    '''

    result = execute_sql_query(query, tuple(edge.values()))

    # If result is None, the edge already exists - fetch its ID
    if result is None:
        existing = get_edge_by_label(
            edge.get('startNodeId'),
            edge.get('label'),
            edge.get('claimId')
        )
        return existing['id'] if existing else None

    return result['id']

def get_node_by_uri(node_uri):
    """Retrieve a Node from the database by its nodeUri value."""
    select_node_sql = """
        SELECT id, "nodeUri", name, "entType", descrip, image, thumbnail, "editedAt", "editedBy"
        FROM "Node"
        WHERE "nodeUri" = %s;
    """
    row = execute_sql_query(select_node_sql, (node_uri,))

    if row is None:
        print("{} not found in db".format(node_uri))
        return None

    return {
        "id": row["id"],
        "nodeUri": row["nodeUri"],
        "name": row["name"],
        "entType": row["entType"],
        "descrip": row["descrip"],
        "image": row["image"],
        "thumbnail": row["thumbnail"],
        "editedAt": row["editedAt"],
        "editedBy": row["editedBy"],
    }

def get_edge_by_label(start_node_id, label, claim_id):
    """Retrieve an Edge from the database by startNodeId, label, and claimId.

    New model: Each claim has at most ONE edge of each label type (subject/object/source).
    """
    select_edge_sql = """
        SELECT id, "startNodeId", "endNodeId", label, thumbnail, "claimId"
        FROM "Edge"
        WHERE "startNodeId" = %s AND label = %s AND "claimId" = %s;
    """
    row = execute_sql_query(select_edge_sql, (start_node_id, label, claim_id))
    if row is None:
        return None

    return {
        "id": row["id"],
        "startNodeId": row["startNodeId"],
        "endNodeId": row["endNodeId"],
        "label": row["label"],
        "thumbnail": row["thumbnail"],
        "claimId": row["claimId"],
    }

# Keep old function name for backwards compatibility during transition
def get_edge_by_endpoints(start_node_id, end_node_id, claim_id):
    """DEPRECATED: Use get_edge_by_label instead.

    This function is kept for backwards compatibility but may not work correctly
    with the new claims-as-nodes model where uniqueness is based on (startNodeId, label, claimId).
    """
    select_edge_sql = """
        SELECT id, "startNodeId", "endNodeId", label, thumbnail, "claimId"
        FROM "Edge"
        WHERE "startNodeId" = %s AND "endNodeId" = %s AND "claimId" = %s;
    """
    row = execute_sql_query(select_edge_sql, (start_node_id, end_node_id, claim_id))
    if row is None:
        return None

    return {
        "id": row["id"],
        "startNodeId": row["startNodeId"],
        "endNodeId": row["endNodeId"],
        "label": row["label"],
        "thumbnail": row["thumbnail"],
        "claimId": row["claimId"],
    }

def get_claim_image(claim_id):
    """Get the first image URL for a claim from the Image table.

    Returns the image URL if found, None otherwise.
    """
    query = 'SELECT url FROM "Image" WHERE "claimId" = %s LIMIT 1'
    result = execute_sql_query(query, (claim_id,))
    return result['url'] if result else None

def del_claim(claim_id):
    if not claim_id:
        raise Exception("A non-zero non-null claim id is required")

    with get_db_cursor() as cur:
        # delete the edges related to the claim
        cur.execute('DELETE FROM "Edge" WHERE "claimId" = %s', (claim_id,))
        cur.execute('DELETE FROM "Claim" WHERE id = %s', (claim_id,))
