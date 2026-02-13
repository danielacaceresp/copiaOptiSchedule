import math
import unicodedata
from collections import defaultdict

import pandas as pd
import pulp
import streamlit as st

from config import DIAS, HORAS


def _normalizar_lista_carreras(valor):
    if valor is None:
        return []
    if isinstance(valor, list):
        partes = valor
    else:
        partes = str(valor).replace("|", ",").replace(";", ",").split(",")
    return [p.strip().lower() for p in partes if p and str(p).strip()]


def _sin_tildes(texto):
    base = "".join(c for c in unicodedata.normalize("NFD", str(texto)) if unicodedata.category(c) != "Mn")
    return "".join(c for c in base if c.isalnum() or c.isspace())


def _docente_pertenece_carrera(ing, carrera_target):
    carreras_raw = _normalizar_lista_carreras(ing.get("carreras", ""))
    carreras = [_sin_tildes(c) for c in carreras_raw]
    carrera_obj = _sin_tildes(str(carrera_target).strip().lower())
    return "todas" in carreras or "basicas" in carreras or carrera_obj in carreras


def _mapear_disponibilidad(ingenieros):
    disp_map = defaultdict(list)
    all_slots = set()

    for ing in ingenieros:
        disponibilidad = ing.get("disponibilidad", [])
        if isinstance(disponibilidad, str):
            disponibilidad = disponibilidad.split(";")

        for slot in disponibilidad:
            partes = str(slot).strip().split(" ")
            if len(partes) < 2:
                continue

            dia, hora = partes[0], partes[1]
            if dia in DIAS:
                disp_map[ing["id"]].append((dia, hora))
                all_slots.add((dia, hora))

    return disp_map, sorted(all_slots, key=lambda x: (DIAS.index(x[0]), x[1]))


def _es_asignacion_viable(materia, aula, ignorar_errores=False):
    if ignorar_errores:
        return True

    es_virtual = "VIRTUAL" in str(aula.get("nombre", "")).upper()
    capacidad_aula = int(aula.get("capacidad", 0) or 0)
    alumnos = int(materia.get("alumnos", 0) or 0)
    cap_ok = es_virtual or capacidad_aula >= alumnos

    req_lab = str(materia.get("req_lab", "NO")).upper().strip()
    tipo_aula = str(aula.get("tipo", "TEORIA")).upper().strip()
    tipo_ok = (req_lab == "SI" and tipo_aula == "LAB") or (req_lab != "SI" and (tipo_aula == "TEORIA" or es_virtual))

    return cap_ok and tipo_ok


def _crear_indices_variables(materias, aulas, disp_map, slots_ocupados, ids_docentes_validos, ignorar_errores=False):
    vars_index = []
    errores = []

    for materia in materias:
        docente_id = materia.get("docente_id")
        if docente_id not in ids_docentes_validos:
            errores.append(
                f"Docente invalido en materia '{materia.get('nombre', 'Sin Nombre')}' (ID: {docente_id})."
            )
            continue

        posibles = 0
        for aula in aulas:
            if not _es_asignacion_viable(materia, aula, ignorar_errores=ignorar_errores):
                continue

            for dia, hora in disp_map.get(docente_id, []):
                if (aula.get("nombre"), dia, hora) in slots_ocupados:
                    continue
                vars_index.append((materia["id"], aula["id"], dia, hora))
                posibles += 1

        if posibles == 0:
            errores.append(f"Sin opciones viables para materia '{materia.get('nombre', 'Sin Nombre')}'.")

    return vars_index, errores


def _agregar_restricciones_base(prob, x, vars_index, materias, aulas, all_active_slots):
    # Cumplimiento academico por materia
    for materia in materias:
        bloques = math.ceil(float(materia.get("horas", 0) or 0) / 2)
        valid = [k for k in vars_index if k[0] == materia["id"]]
        if valid:
            prob += pulp.lpSum(x[k] for k in valid) == bloques

    # Unicidad de aula por franja
    for aula in aulas:
        if "VIRTUAL" in str(aula.get("nombre", "")).upper():
            continue

        for dia, hora in all_active_slots:
            valid = [k for k in vars_index if k[1] == aula["id"] and k[2] == dia and k[3] == hora]
            if valid:
                prob += pulp.lpSum(x[k] for k in valid) <= 1

    # Un docente no puede estar en dos clases a la vez
    docente_a_materias = defaultdict(list)
    for materia in materias:
        docente_a_materias[materia["docente_id"]].append(materia["id"])

    for _, mats in docente_a_materias.items():
        for dia, hora in all_active_slots:
            valid = [k for k in vars_index if k[0] in mats and k[2] == dia and k[3] == hora]
            if valid:
                prob += pulp.lpSum(x[k] for k in valid) <= 1

    # Un semestre no puede tener dos materias en la misma franja
    semestre_a_materias = defaultdict(list)
    for materia in materias:
        semestre_a_materias[materia["semestre"]].append(materia["id"])

    for _, mats in semestre_a_materias.items():
        for dia, hora in all_active_slots:
            valid = [k for k in vars_index if k[0] in mats and k[2] == dia and k[3] == hora]
            if valid:
                prob += pulp.lpSum(x[k] for k in valid) <= 1

    return docente_a_materias, semestre_a_materias


def _agregar_restriccion_fatiga(prob, x, vars_index, semestre_a_materias):
    # Evitar 3 bloques consecutivos en un mismo semestre y dia
    max_inicio = max(len(HORAS) - 2, 0)
    for _, mats in semestre_a_materias.items():
        for dia in DIAS:
            for i in range(max_inicio):
                ventana = {HORAS[i], HORAS[i + 1], HORAS[i + 2]}
                valid = [k for k in vars_index if k[0] in mats and k[2] == dia and k[3] in ventana]
                if valid:
                    prob += pulp.lpSum(x[k] for k in valid) <= 2


def _agregar_restriccion_carga_docente(prob, x, vars_index, docente_a_materias, max_bloques_docente_dia):
    for _, mats in docente_a_materias.items():
        for dia in DIAS:
            valid = [k for k in vars_index if k[0] in mats and k[2] == dia]
            if valid:
                prob += pulp.lpSum(x[k] for k in valid) <= max_bloques_docente_dia


def _agregar_restriccion_huecos(prob, x, vars_index, semestre_a_materias, max_huecos_semestre_dia=2):
    """
    Restriccion de huecos por semestre y dia.
    Si hay clases en (s,d), la ventana [inicio, fin] no puede exceder
    en mas de 2 bloques al total de bloques dictados.
    """
    m_big = len(HORAS)
    hora_inicio = pulp.LpVariable.dicts(
        "hora_inicio",
        ((sem, dia) for sem in semestre_a_materias for dia in DIAS),
        lowBound=0,
        upBound=m_big,
        cat="Continuous",
    )
    hora_fin = pulp.LpVariable.dicts(
        "hora_fin",
        ((sem, dia) for sem in semestre_a_materias for dia in DIAS),
        lowBound=0,
        upBound=m_big,
        cat="Continuous",
    )
    hay_clase = pulp.LpVariable.dicts(
        "hay_clase",
        ((sem, dia) for sem in semestre_a_materias for dia in DIAS),
        cat="Binary",
    )

    for sem, mats in semestre_a_materias.items():
        for dia in DIAS:
            total_bloques = pulp.lpSum(
                x[k] for k in vars_index if k[0] in mats and k[2] == dia
            )

            # Activa la restriccion solo cuando hay clases.
            prob += total_bloques >= hay_clase[(sem, dia)]
            prob += total_bloques <= m_big * hay_clase[(sem, dia)]
            prob += hora_inicio[(sem, dia)] <= m_big * hay_clase[(sem, dia)]
            prob += hora_fin[(sem, dia)] <= m_big * hay_clase[(sem, dia)]

            for idx_h, hora in enumerate(HORAS):
                x_sum_slot = pulp.lpSum(
                    x[k] for k in vars_index if k[0] in mats and k[2] == dia and k[3] == hora
                )

                # Inicio: hora_inicio[s,d] <= h + M * (1 - sum x)
                prob += hora_inicio[(sem, dia)] <= idx_h + m_big * (1 - x_sum_slot)

                # Fin: hora_fin[s,d] >= (h+1) * sum x
                prob += hora_fin[(sem, dia)] >= (idx_h + 1) * x_sum_slot

            # Compacidad final: (fin - inicio) - bloques <= max_huecos (si hay clases)
            prob += (
                hora_fin[(sem, dia)] - hora_inicio[(sem, dia)] - total_bloques
                <= max_huecos_semestre_dia + m_big * (1 - hay_clase[(sem, dia)])
            )


def _armar_dataframe_resultado(x, vars_index, materias, aulas, ingenieros, carrera_target):
    materia_map = {m["id"]: m for m in materias}
    aula_map = {a["id"]: a for a in aulas}
    docente_map = {d["id"]: d for d in ingenieros}
    resultados = []

    for key in vars_index:
        if pulp.value(x[key]) == 1:
            m = materia_map.get(key[0], {})
            a = aula_map.get(key[1], {})
            d = docente_map.get(m.get("docente_id"), {})
            resultados.append(
                {
                    "Carrera": m.get("carrera", carrera_target),
                    "Semestre": m.get("semestre", 1),
                    "Día": key[2],
                    "Hora": key[3],
                    "Materia": m.get("nombre", "Unknown"),
                    "Aula": a.get("nombre", "Unknown"),
                    "Docente": d.get("nombre", "Sin Asignar"),
                }
            )

    df = pd.DataFrame(resultados)
    if df.empty:
        return df

    df["Día"] = pd.Categorical(df["Día"], categories=DIAS, ordered=True)
    return df.sort_values(by=["Semestre", "Día", "Hora"])


def ejecutar_optimizacion(
    ingenieros,
    materias,
    aulas,
    carrera_target,
    slots_ocupados=set(),
    ignorar_errores=False,
    max_bloques_docente_dia=4,
    max_huecos_semestre_dia=2,
):
    """
    Modelo de asignacion con variables binarias x[m, a, d, h].
    """
    materias_filtradas = [m for m in materias if m.get("carrera") == carrera_target]
    if not materias_filtradas:
        st.error(f"No se encontraron materias para: {carrera_target}")
        return None

    ingenieros_filtrados = [ing for ing in ingenieros if _docente_pertenece_carrera(ing, carrera_target)]
    ids_docentes_carrera = {ing["id"] for ing in ingenieros_filtrados}

    # Exclusividad por carrera: solo materias cuyo docente pertenece a la carrera seleccionada.
    materias_filtradas = [m for m in materias_filtradas if m.get("docente_id") in ids_docentes_carrera]
    if not materias_filtradas:
        st.error(f"No hay materias con docentes validos para la carrera: {carrera_target}")
        return None

    disp_map, all_active_slots = _mapear_disponibilidad(ingenieros_filtrados)
    vars_index, errores = _crear_indices_variables(
        materias_filtradas,
        aulas,
        disp_map,
        slots_ocupados,
        ids_docentes_carrera,
        ignorar_errores=ignorar_errores,
    )

    if errores and not ignorar_errores:
        st.markdown(
            "<div class='error-box'><b>Conflictos detectados:</b><br>" + "<br>".join(errores) + "</div>",
            unsafe_allow_html=True,
        )
        return None

    if not vars_index:
        st.error("No existen variables de decision viables para construir el modelo.")
        return None

    prob = pulp.LpProblem("Horario_Facultad", pulp.LpMinimize)
    x = pulp.LpVariable.dicts("x", vars_index, cat="Binary")
    prob += 0

    docente_a_materias, semestre_a_materias = _agregar_restricciones_base(
        prob,
        x,
        vars_index,
        materias_filtradas,
        aulas,
        all_active_slots,
    )

    _agregar_restriccion_fatiga(prob, x, vars_index, semestre_a_materias)
    _agregar_restriccion_carga_docente(
        prob,
        x,
        vars_index,
        docente_a_materias,
        max_bloques_docente_dia,
    )
    _agregar_restriccion_huecos(
        prob,
        x,
        vars_index,
        semestre_a_materias,
        max_huecos_semestre_dia=max_huecos_semestre_dia,
    )

    prob.solve(pulp.PULP_CBC_CMD(msg=0))
    estado = pulp.LpStatus.get(prob.status, "Unknown")

    if estado == "Optimal":
        return _armar_dataframe_resultado(
            x,
            vars_index,
            materias_filtradas,
            aulas,
            ingenieros_filtrados,
            carrera_target,
        )

    if estado == "Infeasible":
        st.error("Infeasible: no se encontro solucion matematica con las restricciones actuales.")
    else:
        st.error(f"No se obtuvo solucion optima. Estado del solver: {estado}.")

    return None
