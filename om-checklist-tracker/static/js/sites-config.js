/**
 * India Operations Site Map — Company Site Coordinates & Mesh Configuration
 *
 * Edit `sites` below to add, remove, or update your actual O&M site locations.
 * Coordinates use [longitude, latitude] (WGS84).
 */
window.INDIA_SITE_MAP_CONFIG = {
  sites: [
    {
      id: 'AUC',
      name: 'Auchandi',
      city: 'Auchandi',
      state: 'Delhi',
      coordinates: [77.0195, 28.8183],
      status: 'Online',
      role: 'Delhi Solar Site',
      load: 84,
    },
    {
      id: 'DHA',
      name: 'Dhansa',
      city: 'Dhansa',
      state: 'Delhi',
      coordinates: [76.8758, 28.5453],
      status: 'Online',
      role: 'Delhi Solar Site',
      load: 88,
    },
    {
      id: 'JHA',
      name: 'Jhatikara',
      city: 'Jhatikara',
      state: 'Delhi',
      coordinates: [76.9436, 28.5567],
      status: 'Online',
      role: 'Delhi Solar Site',
      load: 82,
    },
    {
      id: 'SPM',
      name: 'SPM Narmadapuram',
      city: 'SPM Narmadapuram',
      state: 'Madhya Pradesh',
      coordinates: [77.7289, 22.7441],
      status: 'Online',
      role: 'Madhya Pradesh Site',
      load: 92,
    },
  ],

  routePairs: [
    ['SPM', 'DHA'],
    ['SPM', 'JHA'],
    ['SPM', 'AUC'],
  ],
};
