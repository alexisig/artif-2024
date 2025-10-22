import os
import sys
import logging
import subprocess
import tempfile
from pathlib import Path
from configparser import ConfigParser
from urllib.request import urlretrieve

# Configuration du logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)


def load_config(config_file='env.cfg'):
    """Charge et valide le fichier de configuration."""
    if not os.path.exists(config_file):
        logger.error(f"Fichier de configuration '{config_file}' introuvable.")
        sys.exit(1)

    config = ConfigParser()
    config.read(config_file)

    # Validation des sections requises
    required_sections = ['POSTGRES', 'OCSGE', 'DIRECTORIES']
    for section in required_sections:
        if not config.has_section(section):
            logger.error(f"Section '{section}' manquante dans {config_file}")
            sys.exit(1)

    return config


def run_command(cmd, description, check=True):
    """Exécute une commande shell avec gestion d'erreurs."""
    logger.info(f"{description}...")
    try:
        result = subprocess.run(
            cmd,
            shell=True,
            check=check,
            capture_output=True,
            text=True
        )
        if result.stdout:
            logger.debug(result.stdout)
        return result
    except subprocess.CalledProcessError as e:
        logger.error(f"Échec: {description}")
        logger.error(f"Erreur: {e.stderr}")
        if check:
            sys.exit(1)
        return None


def download_file(url, destination):
    """Télécharge un fichier avec gestion d'erreurs."""
    logger.info(f"Téléchargement depuis {url}...")
    try:
        # Créer le répertoire parent si nécessaire
        Path(destination).parent.mkdir(parents=True, exist_ok=True)
        urlretrieve(url, destination)
        logger.info(f"Téléchargement terminé: {destination}")
    except Exception as e:
        logger.error(f"Échec du téléchargement: {e}")
        sys.exit(1)


def extract_archive(archive_path, extract_to):
    """Extrait une archive 7z."""
    Path(extract_to).mkdir(parents=True, exist_ok=True)
    cmd = f'7z e -y "{archive_path}" -o"{extract_to}"'
    run_command(cmd, "Extraction de l'archive")


def setup_postgis(connection_str):
    """Active l'extension PostGIS."""
    cmd = f'psql -d "{connection_str}" -c "CREATE EXTENSION IF NOT EXISTS postgis;"'
    run_command(cmd, "Configuration de PostGIS")


def import_shapefile(shapefile_path, ogr_connection_str):
    """Importe le shapefile dans PostgreSQL."""
    cmd = (
        f'ogr2ogr -lco OVERWRITE=YES -lco GEOMETRY_NAME=mpoly '
        f'-f PostgreSQL PG:"{ogr_connection_str}" "{shapefile_path}" '
        f'--config PG_USE_COPY YES -nln occupation_sol -nlt PROMOTE_TO_MULTI'
    )
    run_command(cmd, "Import du shapefile dans PostgreSQL")


def create_artificial_surface_table(connection_str):
    """Crée la table des surfaces artificielles via requête SQL optimisée."""
    # Requête SQL optimisée avec IN clauses pour réduire la duplication
    sql_command = '''
DROP TABLE IF EXISTS surface_artificialisee;
CREATE TABLE surface_artificialisee AS
WITH ocsge_classified AS ( /* assign is_artificial value to each object */
    SELECT
    *,
    CASE
        /* CS 1.1 - Codes simplifiés */
        WHEN code_cs IN ('CS1.1.1.1', 'CS1.1.1.2', 'CS1.1.2.1', 'CS1.1.2.2') THEN TRUE
        WHEN code_cs = 'CS1.1.1.1' AND code_us != 'US1.3' THEN TRUE

        /* CS 2.2 - Optimisé avec IN pour éviter la duplication entre CS2.2.1 et CS2.2.2 */
        WHEN code_cs IN ('CS2.2.1', 'CS2.2.2') AND code_us IN (
            'US2', 'US3', 'US5', 'US235',
            'US4.1.1', 'US4.1.2', 'US4.1.3', 'US4.1.4', 'US4.1.5',
            'US4.2', 'US4.3',
            'US6.1', 'US6.2'
        ) THEN TRUE

        ELSE FALSE
    END AS is_artificial
    FROM
    occupation_sol
),
clustered_ocsge AS ( /* group artificial and non_artficial objects by their proximity  */
    SELECT
        is_artificial,
        ST_UnaryUnion(
            unnest(
                ST_ClusterIntersecting(mpoly)
            )
        ) AS mpoly
    FROM
        ocsge_classified
    GROUP BY
        is_artificial
),
artif_nat_by_surface AS ( /* invert is_articicial value if the surface is inferior to 2500m2 */
    SELECT
        CASE
            WHEN ST_Area(mpoly) < 2500 THEN NOT is_artificial
            ELSE is_artificial
        END AS is_artificial,
        mpoly
    FROM
        clustered_ocsge
),
small_built AS ( /* retrieve small built surfaces that are enclaved in natural surfaces */
    SELECT
        is_artificial,
        mpoly
    FROM
        ocsge_classified
    WHERE
        code_cs = 'CS1.1.1.1'
        AND ST_Area(mpoly) < 2500
        AND EXISTS (
			SELECT
				mpoly
			FROM
				artif_nat_by_surface
			WHERE
				ST_Intersects(mpoly, ocsge_classified.mpoly) AND
				is_artificial = false
        )
), artificial_union AS (
    SELECT
        is_artificial,
        mpoly
    FROM
        artif_nat_by_surface
    WHERE
        is_artificial = true
    UNION ALL
    SELECT
        is_artificial,
        mpoly
    FROM
        small_built
), artificial_geom_union AS (
    SELECT
        ST_Union(mpoly) AS mpoly,
        is_artificial
    FROM
        artificial_union
    GROUP BY
        is_artificial
)
SELECT * FROM occupation_sol
WHERE
    ST_Intersects(
        ST_PointOnSurface(mpoly),
        (SELECT mpoly FROM artificial_geom_union)
    );
CREATE INDEX
    surface_artificialisee_idx
ON
    surface_artificialisee
USING gist (mpoly);
'''

    # Exécution de la requête SQL via un fichier temporaire pour éviter les problèmes d'echappement
    with tempfile.NamedTemporaryFile(mode='w', suffix='.sql', delete=False) as f:
        f.write(sql_command)
        sql_file = f.name

    try:
        cmd = f'psql -d "{connection_str}" -f "{sql_file}"'
        run_command(cmd, "Création de la table surface_artificialisee")
    finally:
        # Nettoyage du fichier temporaire
        if os.path.exists(sql_file):
            os.remove(sql_file)


def main():
    """Fonction principale."""
    logger.info("Démarrage du traitement d'artificialisation...")

    # Chargement de la configuration
    config = load_config()

    # Variables de configuration
    DB_NAME = config.get('POSTGRES', 'DB_NAME')
    DB_HOST = config.get('POSTGRES', 'DB_HOST')
    DB_PORT = config.get('POSTGRES', 'DB_PORT')
    DB_USER = config.get('POSTGRES', 'DB_USER')
    DB_PASSWORD = config.get('POSTGRES', 'DB_PASSWORD')

    postgres_connection_str_ogr2ogr = f"dbname='{DB_NAME}' host='{DB_HOST}' port='{DB_PORT}' user='{DB_USER}' password='{DB_PASSWORD}'"
    postgres_connection_str_psql = f"postgresql://{DB_USER}:{DB_PASSWORD}@{DB_HOST}:{DB_PORT}/{DB_NAME}"

    SOURCE = config.get('OCSGE', 'OCSGE_OCCUPATION_DU_SOL_7Z_URL')
    DESTINATION = config.get('DIRECTORIES', 'DOWNLOAD_DESTINATION')
    EXTRACT_DESTINATION = config.get('DIRECTORIES', 'EXTRACT_DESTINATION')

    occupation_du_sol_shapefile_path = f"{EXTRACT_DESTINATION}/{config.get('OCSGE', 'OCCUPATION_DU_SOL_SHAPEFILE_NAME')}"

    # Téléchargement et traitement
    download_file(SOURCE, DESTINATION)
    extract_archive(DESTINATION, EXTRACT_DESTINATION)
    setup_postgis(postgres_connection_str_psql)
    import_shapefile(occupation_du_sol_shapefile_path, postgres_connection_str_ogr2ogr)

    # Création de la table des surfaces artificialisées
    create_artificial_surface_table(postgres_connection_str_psql)

    logger.info("Traitement terminé avec succès!")
    logger.info("La table 'surface_artificialisee' a été créée dans la base de données.")


if __name__ == '__main__':
    main()
