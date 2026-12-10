import os
import shutil
import sqlite3
import random
import psycopg2
from urllib.parse import quote, unquote
from datetime import datetime, timezone
from fastapi import FastAPI, UploadFile, File, Form, HTTPException, Depends, Header, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from typing import List, Optional

from backend.database import get_connection, init_db, PostgresConnectionWrapper, DATABASE_PATH
from backend.ocr import analyze_guide_image
from backend.backup import run_backup, TABLES as BACKUP_TABLES, BACKUP_PREFIX

DBIntegrityError = (sqlite3.IntegrityError, psycopg2.IntegrityError)

class LoginSchema(BaseModel):
    username: str
    password: str


# Initialize Database
init_db()

app = FastAPI(title="Transjulcamp API", version="1.0.0")

# CORS setup
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

UPLOAD_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "uploads")
if not os.path.exists(UPLOAD_DIR):
    os.makedirs(UPLOAD_DIR)

# Helper function to convert SQLite Row to Dict
def to_dict(row):
    return dict(row) if row else None

# Pydantic Schemas for validation
class ContactSchema(BaseModel):
    name: str
    ruc: str
    address: Optional[str] = ""
    phone: Optional[str] = ""
    email: Optional[str] = ""
    credit_limit: float = 0.0
    current_balance: float = 0.0

class DriverSchema(BaseModel):
    name: str
    dni: str
    phone: Optional[str] = ""
    address: Optional[str] = ""
    status: str = "Activo"

class MachinerySchema(BaseModel):
    plate_code: str
    type: str
    driver_id: Optional[int] = None
    accumulated_hours_km: float = 0.0
    maintenance_status: str = "Operativo"

class ProductSchema(BaseModel):
    name: str
    cost: float
    margin: float
    profit: float
    price: float

class GuideSaveSchema(BaseModel):
    guide_number: str
    guide_date: str
    description: Optional[str] = ""
    quantity: float
    unit: str
    project: Optional[str] = ""
    contact_id: Optional[int] = None
    plate_code: Optional[str] = None
    product_id: Optional[int] = None
    driver_id: Optional[int] = None
    signature_detected: int = 0
    hours_worked: float = 0.0
    purchase_order: Optional[str] = ""
    recompra: Optional[str] = ""
    resident: Optional[str] = ""

class ScheduleSchema(BaseModel):
    driver_id: Optional[int] = None
    plate_code: Optional[str] = None
    start_date: str
    end_date: str
    planned_hours: float = 0.0
    project: Optional[str] = ""
    contact_id: Optional[int] = None
    description: Optional[str] = ""

class InvoiceGenerateSchema(BaseModel):
    guide_ids: List[int]
    iva_percentage: float = 15.0

class InvoiceUpdateSchema(BaseModel):
    client_id: int
    invoice_date: str
    subtotal: float
    iva_percentage: float
    iva: float
    total: float

class PaymentSchema(BaseModel):
    amount_paid: float
    withholding_rent: float = 0.0
    withholding_iva: float = 0.0

class RoleSchema(BaseModel):
    name: str
    description: Optional[str] = ""
    can_dashboard: bool = True
    can_ocr: bool = True
    can_planning: bool = True
    can_reports: bool = True
    can_approvals: bool = False
    can_sri: bool = False
    can_collections: bool = False
    can_catalogues: bool = False
    can_infra: bool = False

class UserCreateSchema(BaseModel):
    username: str
    password: str
    role: str

class UserUpdateSchema(BaseModel):
    username: str
    role: str
    password: Optional[str] = ""

PERMISSION_FIELDS = [
    "can_dashboard",
    "can_ocr",
    "can_planning",
    "can_reports",
    "can_approvals",
    "can_sri",
    "can_collections",
    "can_catalogues",
    "can_infra",
]

def _get_role_permissions(cursor, role_name: str):
    cursor.execute("SELECT * FROM roles WHERE name = ?", (role_name,))
    role_row = cursor.fetchone()
    if role_row:
        return {field: bool(role_row[field]) for field in PERMISSION_FIELDS}
    if role_name == "Admin":
        return {field: True for field in PERMISSION_FIELDS}
    return {
        "can_dashboard": True,
        "can_ocr": True,
        "can_planning": True,
        "can_reports": True,
        "can_approvals": role_name == "Supervisor",
        "can_sri": role_name == "Facturador",
        "can_collections": role_name == "Facturador",
        "can_catalogues": False,
        "can_infra": False,
    }

# Security Middleware and Roles Check
@app.middleware("http")
async def db_session_middleware(request: Request, call_next):
    path = request.url.path
    if path.startswith("/api") and path != "/api/login" and request.method != "OPTIONS":
        auth_header = request.headers.get("Authorization")
        if not auth_header or not auth_header.startswith("Bearer "):
            from fastapi.responses import JSONResponse
            return JSONResponse(status_code=401, content={"detail": "No autorizado. Inicie sesión."})
        token = auth_header[len("Bearer "):].strip()
        
        if not token.startswith("mock-token-"):
            from fastapi.responses import JSONResponse
            return JSONResponse(status_code=401, content={"detail": "Token de sesión inválido."})
            
        raw_payload = unquote(token[len("mock-token-"):])
        if "::" in raw_payload:
            parts = raw_payload.split("::", 1)
        else:
            parts = raw_payload.split("-", 1)
        if len(parts) != 2 or not parts[0] or not parts[1]:
            from fastapi.responses import JSONResponse
            return JSONResponse(status_code=401, content={"detail": "Token corrupto."})
            
        username, role = parts[0], parts[1]
        conn = get_connection()
        cursor = conn.cursor()
        try:
            cursor.execute("SELECT * FROM users WHERE username = ? AND role = ?", (username, role))
            user = cursor.fetchone()
            if not user:
                from fastapi.responses import JSONResponse
                return JSONResponse(status_code=401, content={"detail": "Usuario no encontrado o rol incorrecto."})
            perms = _get_role_permissions(cursor, user["role"])
        finally:
            conn.close()
            
        request.state.user = {
            "id": user["id"],
            "username": user["username"],
            "role": user["role"],
            "permissions": perms,
        }
        
        # Enforce Dynamic Role-Based Access Control (RBAC)
        role = user["role"]
        method = request.method

        # 0. Block Users & Roles management unless can_catalogues or Admin
        if (path.startswith("/api/users") or path.startswith("/api/roles")) and not (perms.get("can_catalogues") or role == "Admin"):
            from fastapi.responses import JSONResponse
            return JSONResponse(status_code=403, content={"detail": "Acceso denegado. Permisos insuficientes para gestionar usuarios y roles."})

        # 1. Block catalog modifications unless can_catalogues
        is_catalog_write = False
        catalog_paths = ["/api/contacts", "/api/drivers", "/api/machinery", "/api/products"]
        for cp in catalog_paths:
            if path.startswith(cp):
                if method in ["POST", "PUT", "DELETE"]:
                    is_catalog_write = True
                    break
                    
        if is_catalog_write and not (perms.get("can_catalogues") or role == "Admin"):
            from fastapi.responses import JSONResponse
            return JSONResponse(status_code=403, content={"detail": "Acceso denegado. Permisos insuficientes para modificar catálogos."})
            
        # 2. Block payment (Cobros) unless can_collections
        if path.startswith("/api/invoices/") and path.endswith("/pay") and not perms.get("can_collections"):
            from fastapi.responses import JSONResponse
            return JSONResponse(status_code=403, content={"detail": "Acceso denegado. Su rol no tiene permiso para registrar cobros."})
            
        # 3. Block status updates (Approvals) unless can_approvals
        if path.startswith("/api/invoices/") and path.endswith("/status") and not perms.get("can_approvals"):
            from fastapi.responses import JSONResponse
            return JSONResponse(status_code=403, content={"detail": "Acceso denegado. Su rol no tiene permiso para aprobar/rechazar facturas."})
            
        # 4. Block SRI emissions unless can_sri
        if path.startswith("/api/invoices/") and path.endswith("/emit-sri") and not perms.get("can_sri"):
            from fastapi.responses import JSONResponse
            return JSONResponse(status_code=403, content={"detail": "Acceso denegado. Su rol no tiene permiso para emitir al SRI."})

        # 5. Block infrastructure & cloud monitoring endpoints unless can_infra or Admin
        if path.startswith("/api/infra") and not (perms.get("can_infra") or role == "Admin"):
            from fastapi.responses import JSONResponse
            return JSONResponse(status_code=403, content={"detail": "Acceso denegado. Solo usuarios autorizados pueden acceder a Infraestructura."})

    response = await call_next(request)
    return response

@app.get("/health")
def health_check():
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT 1")
        cursor.fetchone()
        return {"status": "healthy", "service": "transjulcamp", "db": "ok"}
    except Exception as exc:
        return {"status": "degraded", "service": "transjulcamp", "db": "error", "detail": str(exc)}
    finally:
        if conn is not None:
            conn.close()

# --- AUTH ENDPOINTS ---

@app.post("/api/login")
def login(payload: LoginSchema):
    conn = get_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT * FROM users WHERE username = ? AND password = ?", (payload.username.strip(), payload.password))
        user = cursor.fetchone()
        if not user:
            raise HTTPException(status_code=400, detail="Usuario o contraseña incorrectos.")
        perms = _get_role_permissions(cursor, user["role"])
    finally:
        conn.close()
        
    token = "mock-token-" + quote(f"{user['username']}::{user['role']}", safe=":-_")
    return {
        "token": token,
        "username": user["username"],
        "role": user["role"],
        "permissions": perms,
    }


# --- USERS & ROLES CRUD ---

@app.get("/api/users")
def get_users():
    conn = get_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT id, username, role FROM users ORDER BY id ASC")
        return [to_dict(r) for r in cursor.fetchall()]
    finally:
        conn.close()

@app.post("/api/users")
def create_user(u: UserCreateSchema):
    username = u.username.strip()
    role_name = u.role.strip()
    if not username or not u.password:
        raise HTTPException(status_code=400, detail="Usuario y contraseña obligatorios.")
    conn = get_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT name FROM roles WHERE name = ?", (role_name,))
        if not cursor.fetchone():
            raise HTTPException(status_code=400, detail=f"El rol '{role_name}' no existe.")
        cursor.execute("INSERT INTO users (username, password, role) VALUES (?, ?, ?)", (username, u.password, role_name))
        conn.commit()
        return {"id": cursor.lastrowid, "username": username, "role": role_name}
    except DBIntegrityError:
        conn.rollback()
        raise HTTPException(status_code=400, detail="Ya existe un usuario con ese nombre.")
    finally:
        conn.close()

@app.put("/api/users/{id}")
def update_user(id: int, u: UserUpdateSchema):
    username = u.username.strip()
    role_name = u.role.strip()
    if not username:
        raise HTTPException(status_code=400, detail="El nombre de usuario es obligatorio.")
    conn = get_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT * FROM users WHERE id = ?", (id,))
        existing = cursor.fetchone()
        if not existing:
            raise HTTPException(status_code=404, detail="Usuario no encontrado.")

        cursor.execute("SELECT name FROM roles WHERE name = ?", (role_name,))
        if not cursor.fetchone():
            raise HTTPException(status_code=400, detail=f"El rol '{role_name}' no existe.")

        if existing["role"] == "Admin" and role_name != "Admin":
            cursor.execute("SELECT COUNT(*) AS cnt FROM users WHERE role = 'Admin'")
            if int(cursor.fetchone()["cnt"] or 0) <= 1:
                raise HTTPException(status_code=400, detail="Debe existir al menos un usuario con rol Admin.")

        if u.password and u.password.strip():
            cursor.execute("UPDATE users SET username = ?, password = ?, role = ? WHERE id = ?", (username, u.password, role_name, id))
        else:
            cursor.execute("UPDATE users SET username = ?, role = ? WHERE id = ?", (username, role_name, id))
        conn.commit()
        return {"id": id, "username": username, "role": role_name}
    except DBIntegrityError:
        conn.rollback()
        raise HTTPException(status_code=400, detail="Ya existe otro usuario con ese nombre.")
    finally:
        conn.close()

@app.delete("/api/users/{id}")
def delete_user(id: int, request: Request):
    conn = get_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT * FROM users WHERE id = ?", (id,))
        existing = cursor.fetchone()
        if not existing:
            raise HTTPException(status_code=404, detail="Usuario no encontrado.")

        current_username = getattr(request.state, "user", {}).get("username")
        if existing["username"] == current_username:
            raise HTTPException(status_code=400, detail="No puedes eliminar el usuario con el que tienes sesión abierta.")

        if existing["role"] == "Admin":
            cursor.execute("SELECT COUNT(*) AS cnt FROM users WHERE role = 'Admin'")
            if int(cursor.fetchone()["cnt"] or 0) <= 1:
                raise HTTPException(status_code=400, detail="No se puede eliminar el último usuario Admin.")

        cursor.execute("DELETE FROM users WHERE id = ?", (id,))
        conn.commit()
        return {"message": "Usuario eliminado correctamente."}
    finally:
        conn.close()

@app.get("/api/roles")
def get_roles():
    conn = get_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT * FROM roles ORDER BY id ASC")
        rows = cursor.fetchall()
        result = []
        for r in rows:
            item = to_dict(r)
            for field in PERMISSION_FIELDS:
                item[field] = bool(item[field])
            cursor.execute("SELECT COUNT(*) AS cnt FROM users WHERE role = ?", (item["name"],))
            item["user_count"] = int(cursor.fetchone()["cnt"] or 0)
            result.append(item)
        return result
    finally:
        conn.close()

@app.post("/api/roles")
def create_role(r: RoleSchema):
    role_name = r.name.strip()
    if not role_name:
        raise HTTPException(status_code=400, detail="El nombre del rol es obligatorio.")
    conn = get_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("""
            INSERT INTO roles (name, description, can_dashboard, can_ocr, can_planning, can_reports, can_approvals, can_sri, can_collections, can_catalogues, can_infra)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            role_name,
            (r.description or "").strip(),
            1 if r.can_dashboard else 0,
            1 if r.can_ocr else 0,
            1 if r.can_planning else 0,
            1 if r.can_reports else 0,
            1 if r.can_approvals else 0,
            1 if r.can_sri else 0,
            1 if r.can_collections else 0,
            1 if r.can_catalogues else 0,
            1 if r.can_infra else 0,
        ))
        conn.commit()
        return {"id": cursor.lastrowid, "name": role_name}
    except DBIntegrityError:
        conn.rollback()
        raise HTTPException(status_code=400, detail="Ya existe un rol con ese nombre.")
    finally:
        conn.close()

@app.put("/api/roles/{id}")
def update_role(id: int, r: RoleSchema):
    new_name = r.name.strip()
    if not new_name:
        raise HTTPException(status_code=400, detail="El nombre del rol es obligatorio.")
    conn = get_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT * FROM roles WHERE id = ?", (id,))
        existing = cursor.fetchone()
        if not existing:
            raise HTTPException(status_code=404, detail="Rol no encontrado.")

        old_name = existing["name"]
        can_catalogues = 1 if (r.can_catalogues or old_name == "Admin") else 0
        can_infra = 1 if (r.can_infra or old_name == "Admin") else 0
        if old_name == "Admin" and new_name != "Admin":
            raise HTTPException(status_code=400, detail="No se puede cambiar el nombre del rol principal Admin.")

        cursor.execute("""
            UPDATE roles
            SET name = ?, description = ?, can_dashboard = ?, can_ocr = ?, can_planning = ?, can_reports = ?,
                can_approvals = ?, can_sri = ?, can_collections = ?, can_catalogues = ?, can_infra = ?
            WHERE id = ?
        """, (
            new_name,
            (r.description or "").strip(),
            1 if r.can_dashboard else 0,
            1 if r.can_ocr else 0,
            1 if r.can_planning else 0,
            1 if r.can_reports else 0,
            1 if r.can_approvals else 0,
            1 if r.can_sri else 0,
            1 if r.can_collections else 0,
            can_catalogues,
            can_infra,
            id,
        ))
        if old_name != new_name:
            cursor.execute("UPDATE users SET role = ? WHERE role = ?", (new_name, old_name))
        conn.commit()
        return {"id": id, "name": new_name}
    except DBIntegrityError:
        conn.rollback()
        raise HTTPException(status_code=400, detail="Ya existe otro rol con ese nombre.")
    finally:
        conn.close()

@app.delete("/api/roles/{id}")
def delete_role(id: int):
    conn = get_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT * FROM roles WHERE id = ?", (id,))
        existing = cursor.fetchone()
        if not existing:
            raise HTTPException(status_code=404, detail="Rol no encontrado.")
        if existing["name"] == "Admin":
            raise HTTPException(status_code=400, detail="No se puede eliminar el rol principal Admin.")
        cursor.execute("SELECT COUNT(*) AS cnt FROM users WHERE role = ?", (existing["name"],))
        cnt = int(cursor.fetchone()["cnt"] or 0)
        if cnt > 0:
            raise HTTPException(status_code=400, detail=f"No se puede eliminar el rol porque tiene {cnt} usuario(s) asignado(s).")
        cursor.execute("DELETE FROM roles WHERE id = ?", (id,))
        conn.commit()
        return {"message": "Rol eliminado correctamente."}
    finally:
        conn.close()

@app.get("/api/me")
def get_me(request: Request):
    if not hasattr(request.state, "user"):
        raise HTTPException(status_code=401, detail="No autenticado.")
    return request.state.user


# --- API ENDPOINTS ---

# 1. Dashboard Metrics
@app.get("/api/dashboard/kpis")
def get_dashboard_kpis():
    conn = get_connection()
    cursor = conn.cursor()
    try:
        # Total Billed
        cursor.execute("SELECT SUM(total) FROM invoices WHERE approval_status = 'Aprobada'")
        total_billed = cursor.fetchone()[0] or 0.0

        # Cartera por Cobrar (Pending collections)
        cursor.execute("SELECT SUM(amount_pending) FROM invoices WHERE approval_status = 'Aprobada'")
        total_pending = cursor.fetchone()[0] or 0.0

        # Active Machinery
        cursor.execute("SELECT COUNT(*) FROM machinery WHERE maintenance_status = 'Operativo'")
        active_machinery = cursor.fetchone()[0] or 0

        # Unbilled Guides
        cursor.execute("SELECT COUNT(*) FROM work_guides WHERE billing_status = 'Pendiente'")
        unbilled_guides = cursor.fetchone()[0] or 0

        # Outstanding per Client (Top 5)
        cursor.execute("""
            SELECT c.name, SUM(i.amount_pending) as pending
            FROM invoices i
            JOIN contacts c ON i.client_id = c.id
            WHERE i.approval_status = 'Aprobada' AND i.payment_status != 'Pagada'
            GROUP BY c.id
            ORDER BY pending DESC
            LIMIT 5
        """)
        top_debtors = [dict(row) for row in cursor.fetchall()]

        return {
            "total_billed": total_billed,
            "total_pending": total_pending,
            "active_machinery": active_machinery,
            "unbilled_guides": unbilled_guides,
            "top_debtors": top_debtors
        }
    finally:
        conn.close()

@app.get("/api/dashboard/charts")
def get_dashboard_charts():
    conn = get_connection()
    cursor = conn.cursor()
    try:
        # Trips / Work hours per driver
        cursor.execute("""
            SELECT d.name, SUM(g.quantity) as total_work
            FROM work_guides g
            JOIN drivers d ON g.driver_id = d.id
            GROUP BY d.id
        """)
        driver_productivity = [dict(row) for row in cursor.fetchall()]

        # Machinery productivity (hours worked vs maintenance cost approximation)
        cursor.execute("""
            SELECT plate_code, type, accumulated_hours_km,
            (SELECT COUNT(*) FROM work_guides WHERE plate_code = m.plate_code) as total_jobs
            FROM machinery m
        """)
        machinery_productivity = [dict(row) for row in cursor.fetchall()]

        # Revenue generated per vehicle/plate
        cursor.execute("""
            SELECT g.plate_code, SUM(g.quantity * p.price) as revenue
            FROM work_guides g
            JOIN products p ON g.product_id = p.id
            GROUP BY g.plate_code
            ORDER BY revenue DESC
        """)
        revenue_per_vehicle = [dict(row) for row in cursor.fetchall()]

        return {
            "driver_productivity": driver_productivity,
            "machinery_productivity": machinery_productivity,
            "revenue_per_vehicle": revenue_per_vehicle
        }
    finally:
        conn.close()


# 2. Contacts CRUD
@app.get("/api/contacts")
def get_contacts():
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM contacts ORDER BY name ASC")
    rows = cursor.fetchall()
    conn.close()
    return [to_dict(r) for r in rows]

@app.post("/api/contacts")
def create_contact(contact: ContactSchema):
    conn = get_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("""
        INSERT INTO contacts (name, ruc, address, phone, email, credit_limit, current_balance)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (contact.name, contact.ruc, contact.address, contact.phone, contact.email, contact.credit_limit, contact.current_balance))
        conn.commit()
        contact_id = cursor.lastrowid
        return {"id": contact_id, "message": "Contact created successfully"}
    except DBIntegrityError:
        raise HTTPException(status_code=400, detail="RUC/Cédula already exists.")
    finally:
        conn.close()

@app.put("/api/contacts/{id}")
def update_contact(id: int, contact: ContactSchema):
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("""
    UPDATE contacts
    SET name=?, ruc=?, address=?, phone=?, email=?, credit_limit=?, current_balance=?
    WHERE id=?
    """, (contact.name, contact.ruc, contact.address, contact.phone, contact.email, contact.credit_limit, contact.current_balance, id))
    conn.commit()
    conn.close()
    return {"message": "Contact updated successfully"}

@app.delete("/api/contacts/{id}")
def delete_contact(id: int):
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("DELETE FROM contacts WHERE id=?", (id,))
    conn.commit()
    conn.close()
    return {"message": "Contact deleted successfully"}


# 3. Drivers CRUD
@app.get("/api/drivers")
def get_drivers():
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM drivers ORDER BY name ASC")
    rows = cursor.fetchall()
    conn.close()
    return [to_dict(r) for r in rows]

@app.post("/api/drivers")
def create_driver(driver: DriverSchema):
    conn = get_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("""
        INSERT INTO drivers (name, dni, phone, address, status)
        VALUES (?, ?, ?, ?, ?)
        """, (driver.name, driver.dni, driver.phone, driver.address, driver.status))
        conn.commit()
        return {"id": cursor.lastrowid, "message": "Driver created successfully"}
    except DBIntegrityError:
        raise HTTPException(status_code=400, detail="DNI already exists.")
    finally:
        conn.close()

@app.put("/api/drivers/{id}")
def update_driver(id: int, driver: DriverSchema):
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("""
    UPDATE drivers
    SET name=?, dni=?, phone=?, address=?, status=?
    WHERE id=?
    """, (driver.name, driver.dni, driver.phone, driver.address, driver.status, id))
    conn.commit()
    conn.close()
    return {"message": "Driver updated successfully"}

@app.delete("/api/drivers/{id}")
def delete_driver(id: int):
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("DELETE FROM drivers WHERE id=?", (id,))
    conn.commit()
    conn.close()
    return {"message": "Driver deleted successfully"}


# 4. Machinery CRUD
@app.get("/api/machinery")
def get_machinery():
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT m.*, d.name as driver_name 
        FROM machinery m 
        LEFT JOIN drivers d ON m.driver_id = d.id
        ORDER BY plate_code ASC
    """)
    rows = cursor.fetchall()
    conn.close()
    return [to_dict(r) for r in rows]

@app.post("/api/machinery")
def create_machinery(m: MachinerySchema):
    conn = get_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("""
        INSERT INTO machinery (plate_code, type, driver_id, accumulated_hours_km, maintenance_status)
        VALUES (?, ?, ?, ?, ?)
        """, (m.plate_code, m.type, m.driver_id, m.accumulated_hours_km, m.maintenance_status))
        conn.commit()
        return {"id": cursor.lastrowid, "message": "Machinery created successfully"}
    except DBIntegrityError:
        raise HTTPException(status_code=400, detail="Plate code already exists.")
    finally:
        conn.close()

@app.put("/api/machinery/{id}")
def update_machinery(id: int, m: MachinerySchema):
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("""
    UPDATE machinery
    SET plate_code=?, type=?, driver_id=?, accumulated_hours_km=?, maintenance_status=?
    WHERE id=?
    """, (m.plate_code, m.type, m.driver_id, m.accumulated_hours_km, m.maintenance_status, id))
    conn.commit()
    conn.close()
    return {"message": "Machinery updated successfully"}

@app.delete("/api/machinery/{id}")
def delete_machinery(id: int):
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("DELETE FROM machinery WHERE id=?", (id,))
    conn.commit()
    conn.close()
    return {"message": "Machinery deleted successfully"}


# 5. Products CRUD
@app.get("/api/products")
def get_products():
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM products ORDER BY name ASC")
    rows = cursor.fetchall()
    conn.close()
    return [to_dict(r) for r in rows]

@app.post("/api/products")
def create_product(p: ProductSchema):
    conn = get_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("""
        INSERT INTO products (name, cost, margin, profit, price)
        VALUES (?, ?, ?, ?, ?)
        """, (p.name, p.cost, p.margin, p.profit, p.price))
        conn.commit()
        return {"id": cursor.lastrowid, "message": "Product created successfully"}
    except DBIntegrityError:
        raise HTTPException(status_code=400, detail="Product name already exists.")
    finally:
        conn.close()

@app.put("/api/products/{id}")
def update_product(id: int, p: ProductSchema):
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("""
    UPDATE products
    SET name=?, cost=?, margin=?, profit=?, price=?
    WHERE id=?
    """, (p.name, p.cost, p.margin, p.profit, p.price, id))
    conn.commit()
    conn.close()
    return {"message": "Product updated successfully"}

@app.delete("/api/products/{id}")
def delete_product(id: int):
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("DELETE FROM products WHERE id=?", (id,))
    conn.commit()
    conn.close()
    return {"message": "Product deleted successfully"}


# 6. Guides CRUD
@app.get("/api/guides")
def get_guides():
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT g.*, c.name as client_name, d.name as driver_name, p.name as product_name, p.price as product_price
        FROM work_guides g
        LEFT JOIN contacts c ON g.contact_id = c.id
        LEFT JOIN drivers d ON g.driver_id = d.id
        LEFT JOIN products p ON g.product_id = p.id
        ORDER BY g.guide_date DESC, g.id DESC
    """)
    rows = cursor.fetchall()
    conn.close()
    return [to_dict(r) for r in rows]

@app.post("/api/guides")
def save_guide(g: GuideSaveSchema):
    conn = get_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("""
        INSERT INTO work_guides (
            guide_number, guide_date, description, quantity, unit, project, 
            contact_id, plate_code, product_id, driver_id, signature_detected, 
            hours_worked, billing_status, purchase_order, recompra, resident
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'Pendiente', ?, ?, ?)
        """, (g.guide_number, g.guide_date, g.description, g.quantity, g.unit, g.project,
              g.contact_id, g.plate_code, g.product_id, g.driver_id, g.signature_detected,
              g.hours_worked, g.purchase_order, g.recompra, g.resident))
        
        # Automatically update Machinery Horometer/Odómetro if machinery plate is assigned and unit is HORA
        if g.plate_code and g.hours_worked > 0:
            cursor.execute("""
                UPDATE machinery 
                SET accumulated_hours_km = accumulated_hours_km + ? 
                WHERE plate_code = ?
            """, (g.hours_worked, g.plate_code))
            
        conn.commit()
        return {"id": cursor.lastrowid, "message": "Work guide saved successfully"}
    except DBIntegrityError:
        raise HTTPException(status_code=400, detail="Guide number already exists.")
    finally:
        conn.close()

@app.put("/api/guides/{id}")
def update_guide(id: int, g: GuideSaveSchema):
    conn = get_connection()
    cursor = conn.cursor()
    try:
        # Get old values first to adjust horometer if changed
        cursor.execute("SELECT plate_code, hours_worked FROM work_guides WHERE id=?", (id,))
        old = cursor.fetchone()
        
        cursor.execute("""
        UPDATE work_guides
        SET guide_number=?, guide_date=?, description=?, quantity=?, unit=?, project=?,
            contact_id=?, plate_code=?, product_id=?, driver_id=?, signature_detected=?, hours_worked=?,
            purchase_order=?, recompra=?, resident=?
        WHERE id=?
        """, (g.guide_number, g.guide_date, g.description, g.quantity, g.unit, g.project,
              g.contact_id, g.plate_code, g.product_id, g.driver_id, g.signature_detected, g.hours_worked,
              g.purchase_order, g.recompra, g.resident, id))
        
        # Adjust accumulated hours of machinery if modified
        if old:
            # Revert old hours
            if old["plate_code"] and old["hours_worked"] > 0:
                cursor.execute("UPDATE machinery SET accumulated_hours_km = accumulated_hours_km - ? WHERE plate_code = ?", (old["hours_worked"], old["plate_code"]))
            # Add new hours
            if g.plate_code and g.hours_worked > 0:
                cursor.execute("UPDATE machinery SET accumulated_hours_km = accumulated_hours_km + ? WHERE plate_code = ?", (g.hours_worked, g.plate_code))

        conn.commit()
        conn.close()
        return {"message": "Work guide updated successfully"}
    except DBIntegrityError:
        raise HTTPException(status_code=400, detail="Guide number already exists.")

@app.delete("/api/guides/{id}")
def delete_guide(id: int):
    conn = get_connection()
    cursor = conn.cursor()
    try:
        # Revert machinery hours before deleting
        cursor.execute("SELECT plate_code, hours_worked FROM work_guides WHERE id=?", (id,))
        old = cursor.fetchone()
        if old and old["plate_code"] and old["hours_worked"] > 0:
            cursor.execute("UPDATE machinery SET accumulated_hours_km = accumulated_hours_km - ? WHERE plate_code = ?", (old["hours_worked"], old["plate_code"]))
            
        cursor.execute("DELETE FROM work_guides WHERE id=?", (id,))
        conn.commit()
        return {"message": "Work guide deleted successfully"}
    finally:
        conn.close()


# 7. OCR Upload Endpoint
@app.post("/api/upload")
async def upload_guide_file(file: UploadFile = File(...)):
    # Save uploaded file
    file_ext = os.path.splitext(file.filename)[1]
    saved_filename = f"upload_{int(datetime.now().timestamp())}{file_ext}"
    saved_path = os.path.join(UPLOAD_DIR, saved_filename)
    
    with open(saved_path, "wb") as buffer:
        shutil.copyfileobj(file.file, buffer)
        
    # Analyze image using our OCR module
    try:
        extracted = analyze_guide_image(saved_path, original_filename=file.filename)
    except Exception as e:
        logger.error(f"Error in OCR module: {e}")
        # Return empty structured data on failure
        extracted = {
            "guide_number": "", "guide_date": "", "client_name": "", 
            "driver_name": "", "plate_code": "", "project": "", 
            "description": "", "quantity": 1.0, "unit": "VIAJE", 
            "signature_detected": 0, "hours_worked": 0.0,
            "purchase_order": "", "recompra": "", "resident": ""
        }
        
    extracted["image_url"] = f"/uploads/{saved_filename}"

    # --- Match extracted entities to Database IDs ---
    conn = get_connection()
    cursor = conn.cursor()
    try:
        # Match Client
        contact_id = None
        if extracted["client_name"]:
            client_lower = extracted["client_name"].lower()
            if any(k in client_lower for k in ["rip", "conciu", "pip"]):
                contact_id = 1  # RIPCONCIV CONSTRUCTORA
            elif any(k in client_lower for k in ["modena", "moden", "urban", "project s.a."]):
                contact_id = 2  # PROMOTORA Y PROYECTOS URBAN – PROJECT S.A. (MODENA)
            elif any(k in client_lower for k in ["hydr", "hidr", "pac", "hiadra", "hydra"]):
                contact_id = 3  # HYDRIAPAC S.A.
            else:
                cursor.execute("SELECT id FROM contacts WHERE name LIKE ? OR ruc = ?", (f"%{extracted['client_name']}%", extracted["client_name"]))
                match = cursor.fetchone()
                if match:
                    contact_id = match["id"]
        extracted["contact_id"] = contact_id

        # Match Driver
        driver_id = None
        if extracted["driver_name"]:
            cursor.execute("SELECT id FROM drivers WHERE name LIKE ? OR dni = ?", (f"%{extracted['driver_name']}%", extracted["driver_name"]))
            match = cursor.fetchone()
            if match:
                driver_id = match["id"]

        # Match Plate
        plate_code = None
        if extracted["plate_code"]:
            cursor.execute("SELECT plate_code, driver_id FROM machinery WHERE plate_code = ? OR plate_code LIKE ?", (extracted["plate_code"], f"%{extracted['plate_code']}%"))
            match = cursor.fetchone()
            if match:
                plate_code = match["plate_code"]
                # Fallback: if driver not matched by name, use the machinery's assigned driver
                if not driver_id and match["driver_id"]:
                    driver_id = match["driver_id"]
        extracted["plate_code"] = plate_code
        extracted["driver_id"] = driver_id

        # Match Product
        product_id = None
        if extracted["description"]:
            # Try to match product names
            cursor.execute("SELECT id FROM products ORDER BY LENGTH(name) DESC")
            all_products = cursor.fetchall()
            for prod in all_products:
                if prod["id"] == 1 or prod["id"] == 2:  # Skip generic transport/rental matches unless direct match
                    continue
                # Search product name in description
                # e.g., if description contains 'SUB BASE', match that
                cursor.execute("SELECT name FROM products WHERE id=?", (prod["id"],))
                pname = cursor.fetchone()["name"].lower()
                if pname in extracted["description"].lower() or pname in extracted["project"].lower():
                    product_id = prod["id"]
                    break
            
            # Fallback to desalojo or general categories if containing certain keywords
            if not product_id:
                desc_lower = extracted["description"].lower()
                if "desalojo" in desc_lower:
                    product_id = 10  # DESALOJO
                elif "retro" in desc_lower:
                    product_id = 6   # ALQUILER RETROEXCAVADORA
                elif "excavadora" in desc_lower:
                    product_id = 7   # ALQUILER EXCAVADORA
                elif "cama baja" in desc_lower:
                    product_id = 1   # TRANSPORTE CAMA BAJA
                elif "volqueta" in desc_lower:
                    product_id = 2   # ALQUILER VOLQUETA MULA
                elif "base" in desc_lower or "sub base" in desc_lower:
                    product_id = 5   # SUB BASE
                elif "piedra" in desc_lower:
                    product_id = 3   # PIEDRA 3/4
                elif "cascajo" in desc_lower or "cascado" in desc_lower:
                    product_id = 8   # CASCAJO
                elif "ripio" in desc_lower or "ripid" in desc_lower:
                    product_id = 3   # PIEDRA 3/4
        extracted["product_id"] = product_id

        return extracted
    finally:
        conn.close()


# 8. Mass Billing (Generación de Facturas)
@app.post("/api/invoices/generate-mass")
def generate_mass_invoices(payload: InvoiceGenerateSchema):
    if not payload.guide_ids:
        raise HTTPException(status_code=400, detail="No guides selected.")
        
    conn = get_connection()
    cursor = conn.cursor()
    try:
        # Load all selected guides
        placeholders = ",".join("?" for _ in payload.guide_ids)
        cursor.execute(f"""
            SELECT g.*, p.price, p.name as product_name
            FROM work_guides g
            LEFT JOIN products p ON g.product_id = p.id
            WHERE g.id IN ({placeholders}) AND g.billing_status = 'Pendiente'
        """, payload.guide_ids)
        guides = cursor.fetchall()

        if not guides:
            raise HTTPException(status_code=400, detail="None of the selected guides are eligible for billing (must be 'Pendiente').")

        # Group guides by contact_id
        grouped_guides = {}
        for g in guides:
            cid = g["contact_id"]
            if not cid:
                raise HTTPException(status_code=400, detail=f"Guide #{g['guide_number']} has no client assigned. Please edit the guide first.")
            if cid not in grouped_guides:
                grouped_guides[cid] = []
            grouped_guides[cid].append(g)

        generated_invoices = []

        for cid, client_guides in grouped_guides.items():
            # Compute subtotal
            subtotal = 0.0
            for g in client_guides:
                price = g["price"] or 0.0
                subtotal += g["quantity"] * price

            # Compute VAT (IVA)
            iva_rate = payload.iva_percentage / 100.0
            iva = subtotal * iva_rate
            total = subtotal + iva

            # Insert Invoice (Draft / Pendiente status)
            invoice_date = datetime.now().strftime("%Y-%m-%d")
            cursor.execute("""
                INSERT INTO invoices (
                    client_id, invoice_date, subtotal, iva_percentage, iva, 
                    withholding_rent, withholding_iva, total, approval_status, 
                    sri_status, payment_status, amount_paid, amount_pending
                ) VALUES (?, ?, ?, ?, ?, 0.0, 0.0, ?, 'Pendiente', 'Pendiente de Emisión', 'No Pagada', 0.0, ?)
            """, (cid, invoice_date, subtotal, payload.iva_percentage, iva, total, total))
            
            invoice_id = cursor.lastrowid
            
            # Link work guides to this invoice and update their billing status
            guide_ids = [g["id"] for g in client_guides]
            guide_placeholders = ",".join("?" for _ in guide_ids)
            cursor.execute(f"""
                UPDATE work_guides
                SET billing_status = 'En Proceso', invoice_id = ?
                WHERE id IN ({guide_placeholders})
            """, [invoice_id] + guide_ids)

            generated_invoices.append({
                "invoice_id": invoice_id,
                "client_id": cid,
                "subtotal": subtotal,
                "iva": iva,
                "total": total,
                "guides_count": len(client_guides)
            })

        conn.commit()
        return {"message": "Draft invoices generated successfully", "invoices": generated_invoices}
    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=500, detail=f"Error generating invoices: {e}")
    finally:
        conn.close()


# 9. Invoices endpoints
@app.get("/api/invoices")
def get_invoices():
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT i.*, c.name as client_name, c.ruc as client_ruc, c.email as client_email
        FROM invoices i
        JOIN contacts c ON i.client_id = c.id
        ORDER BY i.invoice_date DESC, i.id DESC
    """)
    rows = cursor.fetchall()
    conn.close()
    return [to_dict(r) for r in rows]

@app.get("/api/invoices/{id}")
def get_invoice_detail(id: int):
    conn = get_connection()
    cursor = conn.cursor()
    try:
        # Load Invoice
        cursor.execute("""
            SELECT i.*, c.name as client_name, c.ruc as client_ruc, c.address as client_address, 
                   c.phone as client_phone, c.email as client_email
            FROM invoices i
            JOIN contacts c ON i.client_id = c.id
            WHERE i.id = ?
        """, (id,))
        inv = cursor.fetchone()
        if not inv:
            raise HTTPException(status_code=404, detail="Invoice not found.")

        # Load Linked Guides
        cursor.execute("""
            SELECT g.*, p.name as product_name, p.price as product_price
            FROM work_guides g
            LEFT JOIN products p ON g.product_id = p.id
            WHERE g.invoice_id = ?
            ORDER BY g.guide_date ASC
        """, (id,))
        guides = cursor.fetchall()

        return {
            "invoice": to_dict(inv),
            "guides": [to_dict(g) for g in guides]
        }
    finally:
        conn.close()

# Update Invoice (before approval)
@app.put("/api/invoices/{id}")
def update_invoice(id: int, payload: InvoiceUpdateSchema):
    conn = get_connection()
    cursor = conn.cursor()
    try:
        # Check if invoice exists and is still "Pendiente" (revisable)
        cursor.execute("SELECT approval_status FROM invoices WHERE id=?", (id,))
        inv = cursor.fetchone()
        if not inv:
            raise HTTPException(status_code=404, detail="Invoice not found.")
        if inv["approval_status"] != "Pendiente":
            raise HTTPException(status_code=400, detail="Only pending invoices can be edited.")
            
        cursor.execute("""
            UPDATE invoices
            SET client_id = ?, invoice_date = ?, subtotal = ?, iva_percentage = ?, iva = ?, total = ?, amount_pending = ?
            WHERE id = ?
        """, (payload.client_id, payload.invoice_date, payload.subtotal, payload.iva_percentage, payload.iva, payload.total, payload.total, id))
        
        # Also update linked guides to have the new client contact_id
        cursor.execute("""
            UPDATE work_guides
            SET contact_id = ?
            WHERE invoice_id = ?
        """, (payload.client_id, id))
        
        conn.commit()
        return {"message": "Invoice updated successfully"}
    finally:
        conn.close()

# Delete Invoice (before approval)
@app.delete("/api/invoices/{id}")
def delete_invoice(id: int):
    conn = get_connection()
    cursor = conn.cursor()
    try:
        # Check if invoice exists and is still "Pendiente"
        cursor.execute("SELECT approval_status FROM invoices WHERE id=?", (id,))
        inv = cursor.fetchone()
        if not inv:
            raise HTTPException(status_code=404, detail="Invoice not found.")
        if inv["approval_status"] != "Pendiente":
            raise HTTPException(status_code=400, detail="Only pending invoices can be deleted.")
            
        # Revert linked guides to 'Pendiente' and unlink
        cursor.execute("UPDATE work_guides SET billing_status = 'Pendiente', invoice_id = NULL WHERE invoice_id = ?", (id,))
        
        # Delete invoice
        cursor.execute("DELETE FROM invoices WHERE id = ?", (id,))
        
        conn.commit()
        return {"message": "Invoice deleted successfully and guides reverted to pending."}
    finally:
        conn.close()

# Update approval status (Supervisor role)
@app.put("/api/invoices/{id}/status")
def update_invoice_status(id: int, payload: dict):
    approval_status = payload.get("approval_status")
    rejection_reason = payload.get("rejection_reason", "")
    
    if approval_status not in ["Aprobada", "Rechazada"]:
        raise HTTPException(status_code=400, detail="Invalid approval status.")
        
    conn = get_connection()
    cursor = conn.cursor()
    try:
        # Check current status
        cursor.execute("SELECT approval_status, client_id, total FROM invoices WHERE id=?", (id,))
        inv = cursor.fetchone()
        if not inv:
            raise HTTPException(status_code=404, detail="Invoice not found.")

        old_status = inv["approval_status"]
        
        cursor.execute("""
            UPDATE invoices
            SET approval_status = ?, rejection_reason = ?
            WHERE id = ?
        """, (approval_status, rejection_reason, id))
        
        # If approved, guides billing_status becomes 'Facturado'. If rejected, reverts to 'Pendiente'
        if approval_status == "Aprobada":
            cursor.execute("UPDATE work_guides SET billing_status = 'Facturado' WHERE invoice_id = ?", (id,))
            # Add invoice total to client balance
            cursor.execute("UPDATE contacts SET current_balance = current_balance + ? WHERE id = ?", (inv["total"], inv["client_id"]))
        elif approval_status == "Rechazada":
            cursor.execute("UPDATE work_guides SET billing_status = 'Pendiente', invoice_id = NULL WHERE invoice_id = ?", (id,))
            
        conn.commit()
        return {"message": f"Invoice status updated to {approval_status}"}
    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        conn.close()

# Emit SRI Electronic Invoicing (Facturador role)
@app.post("/api/invoices/{id}/emit-sri")
def emit_sri_invoice(id: int):
    conn = get_connection()
    cursor = conn.cursor()
    try:
        # Load invoice detail
        cursor.execute("""
            SELECT i.*, c.name as client_name, c.ruc as client_ruc, c.email as client_email
            FROM invoices i
            JOIN contacts c ON i.client_id = c.id
            WHERE i.id = ?
        """, (id,))
        inv = cursor.fetchone()
        
        if not inv:
            raise HTTPException(status_code=404, detail="Invoice not found.")
        if inv["approval_status"] != "Aprobada":
            raise HTTPException(status_code=400, detail="Only approved invoices can be emitted to SRI.")
        if inv["sri_status"] == "Autorizada":
            return {"message": "Invoice already authorized by SRI", "access_key": inv["sri_access_key"]}

        # Generate Ecuador 49-digit access key
        # Format: DDMMAAAA01 + RUC + TIPO_AMBIENTE(1 o 2) + SERIE(001001) + SECUENCIAL(9 digitos) + CODIGO_NUMERICO(8 digitos) + TIPO_EMISION(1) + DIGITO_VERIFICADOR
        now_str = datetime.now().strftime("%d%m%Y")
        ruc = inv["client_ruc"].ljust(13, "0")[:13]
        sec = str(id).zfill(9)
        rand_code = "".join(str(random.randint(0, 9)) for _ in range(8))
        key_without_dv = f"{now_str}01{ruc}1001001{sec}{rand_code}1"
        
        # Calculate Modulo 11 verification digit
        factor = 2
        total_sum = 0
        for digit in reversed(key_without_dv):
            total_sum += int(digit) * factor
            factor = factor + 1 if factor < 7 else 2
        digit_ver = 11 - (total_sum % 11)
        if digit_ver == 11:
            digit_ver = 0
        elif digit_ver == 10:
            digit_ver = 1
            
        access_key = f"{key_without_dv}{digit_ver}"

        # Update SRI status in database
        cursor.execute("""
            UPDATE invoices
            SET sri_status = 'Autorizada', sri_access_key = ?
            WHERE id = ?
        """, (access_key, id))

        # Build mock XML
        cursor.execute("""
            SELECT g.*, p.price, p.name as product_name
            FROM work_guides g
            JOIN products p ON g.product_id = p.id
            WHERE g.invoice_id = ?
        """, (id,))
        guides = cursor.fetchall()

        xml_details = ""
        for g in guides:
            xml_details += f"""
            <detalle>
                <codigoPrincipal>{g['product_id']}</codigoPrincipal>
                <descripcion>{g['product_name']} - Obra: {g['project']}</descripcion>
                <cantidad>{g['quantity']}</cantidad>
                <precioUnitario>{g['price']}</precioUnitario>
                <descuento>0.00</descuento>
                <precioTotalSinImpuesto>{g['quantity'] * g['price']}</precioTotalSinImpuesto>
            </detalle>"""

        mock_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<factura id="comprobante" version="1.1.0">
    <infoTributaria>
        <ambiente>1</ambiente>
        <tipoEmision>1</tipoEmision>
        <razonSocial>TRANSJULCAMP S.A.</razonSocial>
        <nombreComercial>TRANSJULCAMP</nombreComercial>
        <ruc>0993171085001</ruc>
        <claveAcceso>{access_key}</claveAcceso>
        <codDoc>01</codDoc>
        <estab>001</estab>
        <ptoEmi>001</ptoEmi>
        <secuencial>{sec}</secuencial>
        <dirMatriz>COLINAS DE LA ALBORADA MZ 726 V.6</dirMatriz>
    </infoTributaria>
    <infoFactura>
        <fechaEmision>{datetime.strptime(inv['invoice_date'], '%Y-%m-%d').strftime('%d/%m/%Y')}</fechaEmision>
        <obligadoContabilidad>SI</obligadoContabilidad>
        <tipoIdentificacionComprador>04</tipoIdentificacionComprador>
        <razonSocialComprador>{inv['client_name']}</razonSocialComprador>
        <identificacionComprador>{inv['client_ruc']}</identificacionComprador>
        <totalSinImpuestos>{inv['subtotal']}</totalSinImpuestos>
        <totalDescuento>0.00</totalDescuento>
        <totalConImpuestos>
            <totalImpuesto>
                <codigo>2</codigo>
                <codigoPorcentaje>2</codigoPorcentaje>
                <baseImponible>{inv['subtotal']}</baseImponible>
                <valor>{inv['iva']}</valor>
            </totalImpuesto>
        </totalConImpuestos>
        <importeTotal>{inv['total']}</importeTotal>
        <moneda>DOLAR</moneda>
    </infoFactura>
    <detalles>
        {xml_details}
    </detalles>
    <signature>
        <ds:Signature xmlns:ds="http://www.w3.org/2000/09/xmldsig#" Id="Signature-TRANSJULCAMP">
            <ds:SignedInfo>
                <ds:SignatureMethod Algorithm="http://www.w3.org/2000/09/xmldsig#rsa-sha1"/>
            </ds:SignedInfo>
            <ds:SignatureValue>MOCK_SIGNATURE_VALUE_TRANSJULCAMP_ELECTRONIC_BILLING</ds:SignatureValue>
        </ds:Signature>
    </signature>
</factura>"""

        conn.commit()
        return {
            "message": "Invoice successfully authorized by SRI Ecuador",
            "access_key": access_key,
            "xml": mock_xml
        }
    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=500, detail=f"SRI Error: {e}")
    finally:
        conn.close()

# Record payment and withholdings (Cobros)
@app.post("/api/invoices/{id}/pay")
def pay_invoice(id: int, payload: PaymentSchema):
    conn = get_connection()
    cursor = conn.cursor()
    try:
        # Load invoice
        cursor.execute("SELECT * FROM invoices WHERE id = ?", (id,))
        inv = cursor.fetchone()
        
        if not inv:
            raise HTTPException(status_code=404, detail="Invoice not found.")
        if inv["approval_status"] != "Aprobada":
            raise HTTPException(status_code=400, detail="Cannot register payments on unapproved invoices.")

        total_to_pay = inv["total"]
        # Add current payment, rent withholding, and IVA withholding to the amount already paid
        new_withholding_rent = inv["withholding_rent"] + payload.withholding_rent
        new_withholding_iva = inv["withholding_iva"] + payload.withholding_iva
        
        # Deduct this payment session's actual cash + retenciones from client balance
        # Wait, the total credit decrease includes the cash paid AND the withholdings (since they count as payment credits)
        total_payment_credit = payload.amount_paid + payload.withholding_rent + payload.withholding_iva
        new_amount_paid = inv["amount_paid"] + total_payment_credit
        
        if new_amount_paid > total_to_pay + 0.01: # allow minor rounding
            raise HTTPException(status_code=400, detail=f"Amount exceeds total invoice amount. Total invoice: {total_to_pay}, Total paid + withholdings: {new_amount_paid}")

        new_amount_pending = total_to_pay - new_amount_paid
        
        # Update payment status
        if new_amount_pending <= 0.05:
            payment_status = "Pagada"
            new_amount_pending = 0.0
        elif new_amount_paid > 0:
            payment_status = "Pago Parcial"
        else:
            payment_status = "No Pagada"

        cursor.execute("""
            UPDATE invoices
            SET amount_paid = ?, amount_pending = ?, payment_status = ?,
                withholding_rent = ?, withholding_iva = ?
            WHERE id = ?
        """, (new_amount_paid, new_amount_pending, payment_status, new_withholding_rent, new_withholding_iva, id))

        # Update client balance
        cursor.execute("""
            UPDATE contacts
            SET current_balance = current_balance - ?
            WHERE id = ?
        """, (total_payment_credit, inv["client_id"]))

        conn.commit()
        return {
            "message": "Payment recorded successfully",
            "payment_status": payment_status,
            "amount_paid": new_amount_paid,
            "amount_pending": new_amount_pending
        }
    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        conn.close()

# --- SCHEDULES CRUD ENDPOINTS ---

@app.get("/api/schedules")
def get_schedules():
    conn = get_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("""
            SELECT s.*, d.name as driver_name, c.name as client_name
            FROM schedules s
            LEFT JOIN drivers d ON s.driver_id = d.id
            LEFT JOIN contacts c ON s.contact_id = c.id
            ORDER BY s.start_date DESC, s.id DESC
        """)
        rows = cursor.fetchall()
        return [to_dict(r) for r in rows]
    finally:
        conn.close()

@app.post("/api/schedules")
def create_schedule(s: ScheduleSchema):
    conn = get_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("""
            INSERT INTO schedules (driver_id, plate_code, start_date, end_date, planned_hours, project, contact_id, description)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """, (s.driver_id, s.plate_code, s.start_date, s.end_date, s.planned_hours, s.project, s.contact_id, s.description))
        conn.commit()
        return {"id": cursor.lastrowid, "message": "Schedule created successfully"}
    finally:
        conn.close()

@app.put("/api/schedules/{id}")
def update_schedule(id: int, s: ScheduleSchema):
    conn = get_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("""
            UPDATE schedules
            SET driver_id = ?, plate_code = ?, start_date = ?, end_date = ?, planned_hours = ?, project = ?, contact_id = ?, description = ?
            WHERE id = ?
        """, (s.driver_id, s.plate_code, s.start_date, s.end_date, s.planned_hours, s.project, s.contact_id, s.description, id))
        conn.commit()
        return {"message": "Schedule updated successfully"}
    finally:
        conn.close()

@app.delete("/api/schedules/{id}")
def delete_schedule(id: int):
    conn = get_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("DELETE FROM schedules WHERE id = ?", (id,))
        conn.commit()
        return {"message": "Schedule deleted successfully"}
    finally:
        conn.close()


# --- INFRASTRUCTURE & CLOUD MONITORING (Admin Only) ---

def _collect_database_stats():
    conn = get_connection()
    cursor = conn.cursor()
    try:
        tables = []
        if isinstance(conn, PostgresConnectionWrapper):
            cursor.execute("SELECT pg_database_size(current_database()) AS db_bytes;")
            db_bytes = int(cursor.fetchone()["db_bytes"] or 0)
            cursor.execute("SELECT count(*) AS cnt FROM pg_stat_activity;")
            connections = int(cursor.fetchone()["cnt"] or 0)
            for tbl in BACKUP_TABLES:
                cursor.execute(f"SELECT count(*) AS cnt, pg_total_relation_size('{tbl}') AS bytes FROM {tbl};")
                row = cursor.fetchone()
                t_bytes = int(row["bytes"] or 0)
                tables.append({
                    "name": tbl,
                    "rows": int(row["cnt"] or 0),
                    "size_kb": round(t_bytes / 1024.0, 1),
                })
            size_mb = round(db_bytes / (1024.0 * 1024.0), 2)
            limit_mb = 500.0
            return {
                "engine": "Supabase PostgreSQL",
                "size_mb": size_mb,
                "limit_mb": limit_mb,
                "percent_used": round((size_mb / limit_mb) * 100.0, 2),
                "connections": connections,
                "tables": tables,
            }
        else:
            db_bytes = os.path.getsize(DATABASE_PATH) if os.path.exists(DATABASE_PATH) else 0
            for tbl in BACKUP_TABLES:
                cursor.execute(f"SELECT count(*) AS cnt FROM {tbl};")
                row = cursor.fetchone()
                tables.append({
                    "name": tbl,
                    "rows": int(row["cnt"] or 0),
                    "size_kb": 0.0,
                })
            size_mb = round(db_bytes / (1024.0 * 1024.0), 2)
            return {
                "engine": "SQLite Local",
                "size_mb": size_mb,
                "limit_mb": 500.0,
                "percent_used": round((size_mb / 500.0) * 100.0, 2),
                "connections": 1,
                "tables": tables,
            }
    finally:
        conn.close()


def _collect_backup_stats():
    bucket_name = os.getenv("BACKUP_BUCKET")
    if not bucket_name:
        return {"available": False, "bucket": None, "count": 0, "items": [], "note": "BACKUP_BUCKET no configurado."}
    try:
        from google.cloud import storage

        blobs = list(storage.Client().list_blobs(bucket_name, prefix=BACKUP_PREFIX))
        blobs = [b for b in blobs if not b.name.endswith("/")]
        blobs.sort(key=lambda b: b.time_created or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
        items = [
            {
                "name": b.name.split("/")[-1],
                "path": f"gs://{bucket_name}/{b.name}",
                "size_kb": round((b.size or 0) / 1024.0, 2),
                "created_at": b.time_created.isoformat() if b.time_created else None,
            }
            for b in blobs[:10]
        ]
        return {
            "available": True,
            "bucket": bucket_name,
            "count": len(blobs),
            "items": items,
            "note": None,
        }
    except Exception as exc:
        return {"available": False, "bucket": bucket_name, "count": 0, "items": [], "note": str(exc)}


def _sum_cloud_run_metric(client, project_id, service_name, metric_type, start_dt, end_dt):
    from google.cloud import monitoring_v3

    interval = monitoring_v3.TimeInterval(start_time=start_dt, end_time=end_dt)
    flt = (
        f'metric.type = "{metric_type}" '
        f'AND resource.type = "cloud_run_revision" '
        f'AND resource.labels.service_name = "{service_name}"'
    )
    total = 0.0
    for series in client.list_time_series(
        request={
            "name": f"projects/{project_id}",
            "filter": flt,
            "interval": interval,
            "view": monitoring_v3.ListTimeSeriesRequest.TimeSeriesView.FULL,
        }
    ):
        for pt in series.points:
            total += float(pt.value.double_value) + float(pt.value.int64_value)
    return total


def _collect_cloud_run_stats():
    project_id = os.getenv("GCP_PROJECT_ID")
    service_name = os.getenv("CLOUD_RUN_SERVICE", "transjulcamp")
    config = {
        "region": "us-central1",
        "cpu": "1 vCPU",
        "memory": "512 MiB",
        "scaling": "0 - 2 instancias",
    }
    if not project_id:
        return {
            "available": False,
            "service": service_name,
            "project_id": None,
            "requests_month": 0,
            "requests_limit": 2000000,
            "cpu_hours_month": 0.0,
            "cpu_limit_hours": 50.0,
            "config": config,
            "note": "GCP_PROJECT_ID no configurado.",
        }
    try:
        from google.cloud import monitoring_v3

        now = datetime.now(timezone.utc)
        month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        client = monitoring_v3.MetricServiceClient()

        requests_total = int(round(_sum_cloud_run_metric(
            client, project_id, service_name, "run.googleapis.com/request_count", month_start, now
        )))
        billable_seconds = _sum_cloud_run_metric(
            client, project_id, service_name, "run.googleapis.com/container/billable_instance_time", month_start, now
        )
        return {
            "available": True,
            "service": service_name,
            "project_id": project_id,
            "requests_month": requests_total,
            "requests_limit": 2000000,
            "cpu_hours_month": round(billable_seconds / 3600.0, 2),
            "cpu_limit_hours": 50.0,
            "config": config,
            "note": None,
        }
    except Exception as exc:
        return {
            "available": False,
            "service": service_name,
            "project_id": project_id,
            "requests_month": 0,
            "requests_limit": 2000000,
            "cpu_hours_month": 0.0,
            "cpu_limit_hours": 50.0,
            "config": config,
            "note": str(exc),
        }


@app.get("/api/infra/status")
def get_infra_status():
    return {
        "database": _collect_database_stats(),
        "backups": _collect_backup_stats(),
        "cloud_run": _collect_cloud_run_stats(),
        "links": {
            "supabase": "https://supabase.com/dashboard/project/mpafgxfhvaaznkhcmqpn",
            "cloud_run": "https://console.cloud.google.com/run/detail/us-central1/transjulcamp/metrics?project=gen-lang-client-0797044467",
            "billing": "https://console.cloud.google.com/billing/0101D4-8A24F9-446C05/reports?groupBy=project",
        },
    }


@app.post("/api/infra/backup-now")
def trigger_manual_backup():
    try:
        result = run_backup()
        return {"message": "Respaldo completado en Google Cloud Storage.", "backup": result}
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Error al crear respaldo: {exc}")


# Mount Static Files (at the end so API endpoints take priority)
static_dir = os.path.join(os.path.dirname(os.path.dirname(__file__)), "static")
if not os.path.exists(static_dir):
    os.makedirs(static_dir)

# Mount uploaded guide files so they can be rendered in the UI
app.mount("/uploads", StaticFiles(directory=UPLOAD_DIR), name="uploads")
app.mount("/", StaticFiles(directory=static_dir, html=True), name="static")
